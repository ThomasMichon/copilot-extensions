"""One remote Session Host preparation barrier for trusted venues."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import json
import logging
import os
import shlex
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, TypeVar

from plugin_resolve.reflection import (
    build_plan, build_prepare_script, parse_prepared, selection_cli_args, selection_spec,
)
from plugin_resolve.target import requires_repository_binding
from worktree_identity import execution_machine_from_fields

_T = TypeVar("_T")


async def local_plugin_request(
    target: Any, workspace: str, environment: dict[str, str],
) -> dict[str, Any] | None:
    """Build a readonly producer plan for the actual allocated checkout."""
    from plugin_resolve.conventions import SETTINGS_RELS
    from plugin_resolve.registration import _settings_document
    from .related_plugins import (
        control_plane_anchors, declared_related_plugins, is_harness_plugin, related_planning_roots,
    )

    if not isinstance(workspace, str) or not workspace.strip():
        raise ValueError("Local plugin preparation requires the allocated execution checkout")
    checkout = Path(workspace).resolve(strict=True)
    if not checkout.is_dir():
        raise ValueError("Local execution checkout is not a directory")
    if not any((parent / ".git").exists() for parent in (checkout, *checkout.parents)):
        return None  # Legacy Gitless launches have no repository registration surface.
    from .spawn_target import REQUEST_OVERRIDES_KEY as _REQUEST_OVERRIDES_KEY

    provenance = (target.venue or {}).get(_REQUEST_OVERRIDES_KEY, {})
    from .privileged_plugins import controller_source

    verified, controller = controller_source(target)
    if not verified:
        controller = await resolve_controller_cwd(
            target, caller_session_id=provenance.get("controller_session_id"),
        )
    def plan_request() -> dict[str, Any]:
        anchors = [Path(controller), *control_plane_anchors()] if controller else None
        plan_roots = related_planning_roots(anchors)
        for root in plan_roots:
            for relative in SETTINGS_RELS:
                _settings_document(root.joinpath(*relative))
        specs = [
            ref.selection()
            for ref in declared_related_plugins(target.project, anchors)
            if not is_harness_plugin(ref.source)
        ]
        plan = build_plan(
            specs, plan_roots, allow_external=True, local_mode="reference",
            target_checkout=checkout, environment=environment,
        )
        return {"repo": str(checkout), **plan, "local_mode": "reference"}

    return await asyncio.to_thread(plan_request)


def _prune_local_projected_plugins(
    workspace: str,
    environment: Mapping[str, str],
    *,
    check_cancelled: Callable[[], None] = lambda: None,
) -> None:
    """Prune stale projection-owned entries from a reused checkout without touching authored settings."""
    import subprocess
    from agent_procutil import no_window_kwargs
    from plugin_resolve.conventions import SETTINGS_RELS
    from plugin_resolve.execution import GIT_REPOSITORY_SELECTORS, execution_environment
    from plugin_resolve.registration import (
        _settings_document, atomic_json, checkout_lock, strict_json,
    )

    check_cancelled()
    try:
        ws = Path(workspace).resolve(strict=True)
        if not ws.is_dir():
            return
        merged_env = {**os.environ, **dict(environment)}
        env = execution_environment(merged_env, ws)
        for selector in GIT_REPOSITORY_SELECTORS:
            env.pop(selector, None)
        top = subprocess.run(
            ["git", "-C", str(ws), "rev-parse", "--show-toplevel"],
            env=env, check=True, capture_output=True, text=True, timeout=30, **no_window_kwargs(),
        )
        repo = Path(top.stdout.strip()).resolve(strict=True)
        gd = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--absolute-git-dir"],
            env=env, check=True, capture_output=True, text=True, timeout=30, **no_window_kwargs(),
        )
        git_dir = Path(gd.stdout.strip()).resolve(strict=True)
    except (OSError, subprocess.CalledProcessError):
        return
    state_dir = git_dir / "copilot-venue-plugins"
    settings_dir = repo / ".github" / "copilot"
    if not state_dir.resolve().is_relative_to(git_dir) or not settings_dir.resolve().is_relative_to(repo):
        return
    receipt_path = state_dir / "ownership.json"
    if not receipt_path.is_file() or receipt_path.is_symlink():
        return
    settings_path = settings_dir / "settings.local.json"
    with checkout_lock(state_dir):
        check_cancelled()
        if (
            not state_dir.resolve().is_relative_to(git_dir)
            or not settings_dir.resolve().is_relative_to(repo)
            or not receipt_path.is_file()
            or receipt_path.is_symlink()
            or settings_path.is_symlink()
        ):
            return
        receipt = strict_json(receipt_path)
        data = _settings_document(settings_path)
        plugins = data.get("enabledPlugins")
        marketplaces = data.get("extraKnownMarketplaces")
        prior_plugins = dict(receipt.get("enabledPlugins", {}))
        prior_marketplaces = dict(receipt.get("extraKnownMarketplaces", {}))
        origins = dict(receipt.get("marketplaceOrigins", {}))
        origin_active = dict(receipt.get("marketplaceOriginActive", {}))
        settings_changed = False
        receipt_changed = False
        for source, value in list(prior_plugins.items()):
            if isinstance(plugins, dict) and source in plugins and plugins[source] == value:
                plugins.pop(source)
                prior_plugins.pop(source)
                settings_changed = True
                receipt_changed = True
            else:
                # Operator modified or removed this entry; relinquish ownership so a
                # later explicit re-enable is never deleted by isolated cleanup.
                prior_plugins.pop(source)
                receipt_changed = True
        needed_marketplaces: set[str] = set()
        scan_roots = [repo] if ws == repo else [repo, ws]
        for scan_root in scan_roots:
            for rel in SETTINGS_RELS:
                if scan_root == repo and rel == (".github", "copilot", "settings.local.json"):
                    layer = data
                else:
                    layer = _settings_document(scan_root.joinpath(*rel))
                for src, enabled in layer.get("enabledPlugins", {}).items():
                    if enabled and "@" in src:
                        needed_marketplaces.add(src.rsplit("@", 1)[1])
        for name, value in list(prior_marketplaces.items()):
            if not isinstance(marketplaces, dict) or name not in marketplaces or marketplaces[name] != value:
                prior_marketplaces.pop(name)
                origins.pop(name, None)
                origin_active.pop(name, None)
                receipt_changed = True
                continue
            if origin_active.get(name) and name in origins and origins[name] is not None:
                marketplaces[name] = origins.pop(name)
                origin_active.pop(name, None)
                prior_marketplaces.pop(name)
                settings_changed = True
                receipt_changed = True
            elif name not in needed_marketplaces:
                marketplaces.pop(name)
                prior_marketplaces.pop(name)
                settings_changed = True
                receipt_changed = True
        if not settings_changed and not receipt_changed:
            return
        check_cancelled()
        receipt["enabledPlugins"] = prior_plugins
        receipt["extraKnownMarketplaces"] = prior_marketplaces
        receipt["marketplaceOrigins"] = origins
        receipt["marketplaceOriginActive"] = origin_active
        if settings_changed:
            atomic_json(settings_path, data)
        atomic_json(receipt_path, receipt)


async def _run_checkout_worker(operation: Callable[[], _T], cancelled: threading.Event) -> _T:
    # A Task wrapping to_thread can be cancelled by asyncio shutdown even
    # while its thread is still mutating the checkout.
    worker = asyncio.get_running_loop().run_in_executor(
        None, contextvars.copy_context().run, operation,
    )
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        cancelled.set()
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except InterruptedError:
                break
        try:
            worker.result()
        except InterruptedError:
            pass
        raise


async def prepare_local_plugins(
    target: Any, workspace: str, environment: dict[str, str], *,
    prepared_context: dict[str, Any] | None = None,
) -> list[str] | None:
    """Prepare the actual local checkout, retaining no copied local payloads."""
    if getattr(target, "plugin_policy", None) == "isolated":
        cancelled = threading.Event()

        def check_isolated_cancelled() -> None:
            if cancelled.is_set():
                raise InterruptedError("Isolated plugin cleanup cancelled")

        await _run_checkout_worker(functools.partial(
            _prune_local_projected_plugins, workspace, environment,
            check_cancelled=check_isolated_cancelled,
        ), cancelled)
        if prepared_context is not None:
            prepared_context.clear()
            prepared_context.update({
                "applicable": False, "cwd": str(Path(workspace).resolve()),
                "plugins": [], "logical_payloads": {},
            })
        return None
    from plugin_resolve.preparation import prepare
    from .transport import _find_copilot, _wrap_batch_for_windows

    request = await local_plugin_request(target, workspace, environment)
    if request is None:
        if prepared_context is not None:
            prepared_context.clear()
            prepared_context.update({
                "applicable": False, "cwd": str(Path(workspace).resolve()),
                "plugins": [], "logical_payloads": {},
            })
        return None
    cancelled = threading.Event()

    def check_cancelled() -> None:
        if cancelled.is_set():
            raise InterruptedError("Local plugin preparation cancelled")

    def prepare_checkout() -> list[str]:
        check_cancelled()
        direct_launch = not target.uses_worktree_owner
        # Managed plans may run opaque setup wrappers. Their selected environment
        # supplies the packaging CLI, not proof of the wrapper's eventual backend.
        executable = _find_copilot(
            environment, cwd=workspace,
            explicit_path=target.copilot_path if direct_launch else None,
        )
        installer_environment = dict(environment)
        command = tuple(_wrap_batch_for_windows([executable], installer_environment))
        prepared = prepare(
            request,
            copilot_command=command, environment=installer_environment, check_cancelled=check_cancelled,
            prepared_context=prepared_context,
        )
        return [arg for directory in prepared.values() for arg in ("--plugin-dir", directory)]

    return await _run_checkout_worker(prepare_checkout, cancelled)


def with_controller_origin(
    target: Any, origin: str, *, caller_session_id: str | None = None,
) -> Any:
    from dataclasses import replace
    from . import __version__ as _bridge_version
    from .provider_refresh_diagnostics import BRIDGE_VERSION_KEY
    from .spawn_target import REQUEST_OVERRIDES_KEY as _REQUEST_OVERRIDES_KEY

    venue = target.venue or {}
    return replace(target, venue={
        **venue, _REQUEST_OVERRIDES_KEY: {
            **venue.get(_REQUEST_OVERRIDES_KEY, {}), "controller_worktree_origin": origin,
            BRIDGE_VERSION_KEY: _bridge_version,
            **({"controller_session_id": caller_session_id} if caller_session_id is not None else {}),
        },
    })


def bind_controller_context(
    target: Any,
    *,
    caller_id: str | None = None,
    caller_owner_ref: str | None = None,
    caller_session_id: str | None = None,
    copilot_args: list[str] | None = None,
) -> Any:
    """Bind metadata-supplied controller/owner/session provenance onto ``target``."""
    from dataclasses import replace

    from .caller_session import normalize_caller_session_id
    from .spawn_target import REQUEST_OVERRIDES_KEY as _REQUEST_OVERRIDES_KEY

    bound = replace(target, copilot_args=list(copilot_args)) if copilot_args is not None else target
    existing_venue = bound.venue if isinstance(bound.venue, dict) else {}
    existing_overrides = existing_venue.get(_REQUEST_OVERRIDES_KEY)
    overrides = existing_overrides if isinstance(existing_overrides, dict) else {}
    controller_origin = overrides.get(
        "controller_worktree_origin",
        "explicit" if bound.caller_worktree is not None else "affinity",
    )
    if caller_id and bound.caller_worktree is None and controller_origin != "explicit":
        bound = replace(bound, caller_worktree=caller_id)
    if caller_owner_ref is not None and bound.caller_owner_ref is None:
        bound = replace(bound, caller_owner_ref=caller_owner_ref)
    effective_session = caller_session_id if caller_session_id is not None else overrides.get("controller_session_id")
    normalized_session = (
        normalize_caller_session_id(str(effective_session))
        if isinstance(effective_session, str) and effective_session
        else None
    )
    return with_controller_origin(
        bound,
        str(controller_origin),
        caller_session_id=normalized_session,
    )


def _controller_machine_matches(row: Mapping[str, object], owner_machine: str) -> bool:
    from machine_transport import split_machine_environment

    recorded = execution_machine_from_fields(row)
    platform = row.get("platform")
    if (
        "machine_identity_version" in row or not isinstance(recorded, str)
        or not isinstance(platform, str) or not platform
    ):
        return recorded == owner_machine
    physical = split_machine_environment(recorded, platform)
    if recorded == owner_machine:
        return True
    requested = split_machine_environment(owner_machine)
    return (
        physical.machine.casefold() == requested.machine.casefold()
        and physical.environment == requested.environment
    )


async def resolve_controller_cwd(
    caller: Any, *, caller_session_id: str | None = None, affinity_id: str | None = None,
) -> str | None:
    """Honor explicit controller context without requiring managed adoption."""
    from .acquisition_authority import read_controller_inventory
    from .acquisition_contract import AcquisitionRefused
    from .caller_project import _OWNER_REF
    from .caller_session import normalize_caller_session_id
    from .routes.worktree_reporting import reported_machine
    from .spawn_target import REQUEST_OVERRIDES_KEY as _REQUEST_OVERRIDES_KEY

    raw_path = getattr(caller, "caller_worktree", None)
    owner = getattr(caller, "caller_owner_ref", None)
    venue = getattr(caller, "venue", None) or {}
    origin = venue.get(_REQUEST_OVERRIDES_KEY, {}).get("controller_worktree_origin")
    if origin not in {None, "explicit", "affinity"}:
        raise RuntimeError("Invalid controller context provenance")
    legacy_affinity = origin is None and owner is None and raw_path is not None and raw_path == affinity_id
    if origin == "affinity" or legacy_affinity:
        try:
            usable = isinstance(raw_path, str) and Path(raw_path).is_absolute() and Path(raw_path).is_dir()
        except OSError:
            usable = False
        if owner is not None or not usable:
            if legacy_affinity and isinstance(raw_path, str) and Path(raw_path).is_absolute():
                logging.getLogger("agent-bridge").warning(
                    "Legacy controller directory unavailable; retaining affinity-only provider discovery"
                )
            raw_path = None
    if origin == "explicit" and raw_path is None:
        raise RuntimeError("Explicit controller context is missing")
    try:
        path = None
        if raw_path is not None:
            if not isinstance(raw_path, str):
                raise ValueError("invalid controller path")
            path = Path(raw_path)
            if not path.is_absolute() or not path.is_dir():
                raise ValueError("unusable controller path")
            path = path.resolve(strict=True)
        if owner is None:
            return str(path) if path is not None else None
        match = _OWNER_REF.fullmatch(owner) if isinstance(owner, str) else None
        if match is None:
            raise ValueError("invalid controller owner")
        if match.group("session") is not None and (
            match.group("session") != normalize_caller_session_id(caller_session_id)
        ):
            raise ValueError("controller owner session differs from caller session")
        machine, project, worktree_id = owner.partition("#")[0].split("/")
        result = await read_controller_inventory(worktree_id, project)
        listed = result.get("worktrees")
        if not isinstance(listed, list):
            raise ValueError("invalid controller owner response")
        rows = [
            row for row in listed
            if isinstance(row, dict) and row.get("id") == worktree_id
        ]
        if len(rows) != 1:
            raise ValueError("controller worktree is not tracked")
        row = rows[0]
        reporting_machine = reported_machine(result)
        machine_matches = (
            _controller_machine_matches(row, machine)
            if reporting_machine is None else reporting_machine == machine
        )
        if (
            row.get("repo") != project or not machine_matches
            or row.get("status") in {"finalized", "complete", "completed", "archived"}
            or not isinstance(row.get("path"), str)
        ):
            raise ValueError("controller identity does not match its owner")
        canonical = Path(row["path"])
        if not canonical.is_absolute() or not canonical.is_dir():
            raise ValueError("unusable owned controller path")
        canonical = canonical.resolve(strict=True)
        if path is not None and canonical != path:
            raise ValueError("controller path differs from owned checkout")
    except AcquisitionRefused as exc:
        detail = str(exc).strip()
        suffix = f" ({exc.code}: {detail})" if detail else f" ({exc.code})"
        raise RuntimeError(f"Venue controller context could not be verified{suffix}") from exc
    except (OSError, ValueError, RuntimeError) as exc:
        raise RuntimeError("Venue controller context could not be verified") from exc
    return str(canonical)


async def _registered_target_binding(repository: str) -> dict[str, Any]:
    from plugin_activation import normalize_remote
    from .acquisition_authority import worktree_command
    from .acquisition_contract import AcquisitionRefused

    try:
        inventory = await worktree_command(["repos", "list", "--strict", "--json"], None)
    except AcquisitionRefused as exc:
        if exc.code != "worktrees_unavailable":
            raise
        logging.getLogger("agent-bridge").warning(
            "Target-relative plugin ownership is unavailable without the repository registry",
        )
        return {}
    if inventory.get("inventory_authority") != "complete" or not isinstance(inventory.get("repos"), list):
        raise RuntimeError("Target plugin ownership requires a complete repository registry")
    remote = repository
    if "://" not in remote and ":" not in remote and remote.count("/") == 1:
        remote = f"https://github.com/{remote}"
    identity = normalize_remote(remote)
    if identity and identity.startswith("network:github.com/"):
        identity = identity.casefold()
    bound_roots = []
    for row in inventory["repos"]:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str):
            raise RuntimeError("Repository registry returned an invalid target binding")
        registered_remote = normalize_remote(row.get("remote", ""))
        if registered_remote and registered_remote.startswith("network:github.com/"):
            registered_remote = registered_remote.casefold()
        if row["name"] != repository and not (
            identity and not identity.startswith("file-relative:") and registered_remote == identity
        ):
            continue
        found = await worktree_command(
            ["repos", "find", row["name"], "--registered-only", "--json"], None,
        )
        if (
            found.get("registration") != "ready" or found.get("name") != row["name"]
            or found.get("remote") != row.get("remote") or not isinstance(found.get("path"), str)
        ):
            raise RuntimeError("Registered target plugin ownership changed during resolution")
        root = Path(found["path"])
        if not root.is_absolute():
            raise RuntimeError("Registered target plugin source is not an absolute path")
        bound_roots.append(root.resolve(strict=True))
    return {
        "target_repository": identity if identity and not identity.startswith("file-relative:") else repository,
        "target_source_roots": bound_roots,
    } if bound_roots else {}


async def venue_plugin_plan(
    target: dict[str, Any], *, caller: Any = None, controller_cwd: str | None = None,
    codespace: bool = False, layered_related: bool = False, plugin_policy: str | None = None,
) -> dict[str, Any]:
    """Select current-controller plugins independently of the receiver transport.

    ``layered_related`` reads related selections from the Worktrees owner's
    layered view (container and SSH preparation); CodeSpace plans keep the
    committed ``related.yaml`` lane.
    """
    if (plugin_policy or target.get("plugin_policy") or getattr(caller, "plugin_policy", None)) == "isolated":
        return {"plugins": []}
    from .related_plugins import (
        control_plane_anchors, is_harness_plugin, layered_related_selection, related_planning_roots,
        related_plugins_for_repo,
    )
    from .session_host.container_transport import _run_provider
    from .transport import _reresolve_stale_interpreter

    if (
        target.get("security_profile") == "restricted"
        or target.get("effective_security_profile") == "restricted"
        or target.get("configured_security_profile") == "restricted"
        or target.get("observed_security_profile") == "restricted"
    ):
        raise RuntimeError("Restricted venues cannot receive host plugin projection")
    if controller_cwd is None:
        from .spawn_target import REQUEST_OVERRIDES_KEY

        provenance = (getattr(caller, "venue", None) or {}).get(REQUEST_OVERRIDES_KEY, {})
        session_id = provenance.get("controller_session_id")
        controller_cwd = await resolve_controller_cwd(
            caller, **({"caller_session_id": session_id} if session_id is not None else {}),
        )
    anchors = [Path(controller_cwd), *control_plane_anchors()] if controller_cwd is not None else None
    plan_roots = related_planning_roots(anchors)
    specs = [selection_spec(value) for value in target.get("related_plugins", [])]
    selected_related = {
        spec["source"]: spec for spec in specs if not is_harness_plugin(spec["source"])
    }
    if target.get("repo"):
        layered = None
        if layered_related and not (target.get("plugin_plan") or codespace):
            layered = await asyncio.to_thread(layered_related_selection, target["repo"], anchors)
        if layered is not None:
            # The seeded ``related_plugins`` come from the committed-file lane; a layered view supersedes them.
            selected_related = {}
            refs = layered
        else:
            refs = related_plugins_for_repo(target["repo"], anchors=anchors)
        for ref in refs:
            spec = ref.selection()
            if not is_harness_plugin(spec["source"]):
                selected_related.setdefault(spec["source"], spec)
    plan: dict[str, Any] = {"plugins": []}
    provider = target.get("provider_command")
    codespace = target.get("plugin_plan") or codespace
    if codespace and not provider:
        from .provider_sources import discover_provider_manifests
        manifest = discover_provider_manifests().get("codespace")
        if manifest is None:
            raise RuntimeError("Codespace plugin preparation requires its active provider")
        provider = manifest.command
    if codespace:
        provider = _reresolve_stale_interpreter(list(provider or ()))
        command = [*provider, "plugin-plan", target["name"]]
        if target.get("repo"):
            command += ["--repo", target["repo"]]
        if controller_cwd is not None:
            command += ["--plugin-root", controller_cwd]
        for spec in selected_related.values():
            if spec.get("allow_missing"):
                command += selection_cli_args(spec)
        if controller_cwd is not None:
            rc, out, _err = await _run_provider(command, timeout=120, cwd=controller_cwd)
        else:
            rc, out, _err = await _run_provider(command, timeout=120)
        if rc:
            raise RuntimeError("Venue provider could not select required plugins")
        plan = json.loads(out)
    if selected_related:
        binding: dict[str, Any] = {}
        if target.get("repo") and requires_repository_binding(list(selected_related.values()), plan_roots):
            binding = await _registered_target_binding(target["repo"])
        related = build_plan(list(selected_related.values()), plan_roots, **binding)
        if (
            plan.get("target_repository") and related.get("target_repository")
            and plan["target_repository"] != related["target_repository"]
        ):
            raise RuntimeError("Provider and related plugins disagree on the execution repository")
        selected = {item["source"]: item for item in plan["plugins"]}
        for item in related["plugins"]:
            provider_item = selected.get(item["source"])
            if provider_item is not None and item.get("resolve_on_target"):
                if item.get("allow_missing"):
                    selected[item["source"]] = {**provider_item, "allow_missing": True}
                continue
            selected[item["source"]] = {
                **item, "enable": provider_item["enable"] if provider_item is not None else item["enable"],
            }
        plan = {
            **plan,
            "plugins": list(selected.values()),
            "marketplaces": {**plan.get("marketplaces", {}), **related.get("marketplaces", {})},
            **({"target_repository": related["target_repository"]} if related.get("target_repository") else {}),
        }
    return plan


async def prepare_venue_plugins(
    target: dict[str, Any], transport: Any, workspace: str, *, prelude: str = "",
    remote_env: str | None = None, caller: Any = None, controller_cwd: str | None = None,
    plugin_policy: str | None = None,
) -> list[str]:
    effective_policy = plugin_policy or target.get("plugin_policy") or getattr(caller, "plugin_policy", None)
    base_ws = target.get("workspace_folder")
    guard_line = ""
    if isinstance(base_ws, str) and base_ws.strip() and base_ws.strip() != workspace:
        from .subtree_targeting import remote_subdir_guard_prelude

        guard_line = remote_subdir_guard_prelude(base_ws.strip(), workspace) + "true\n"
    if effective_policy == "isolated":
        from plugin_resolve.execution import GIT_REPOSITORY_SELECTORS

        environment = f". {shlex.quote(remote_env)};\n" if remote_env else ""
        ws_q = shlex.quote(workspace)
        unset_git = " ".join(f"-u {shlex.quote(k)}" for k in sorted(GIT_REPOSITORY_SELECTORS))
        script = (
            f"{environment}{prelude}\n"
            f"{guard_line}"
            f"_ab_repo=$(env {unset_git} git -C {ws_q} rev-parse --show-toplevel 2>/dev/null || true)\n"
            f"_ab_git_dir=$(env {unset_git} git -C {ws_q} rev-parse --absolute-git-dir 2>/dev/null || true)\n"
            'if [ -n "$_ab_repo" ] && [ -n "$_ab_git_dir" ] && [ -f "$_ab_git_dir/copilot-venue-plugins/ownership.json" ]; then\n'
            f'python3 - "$_ab_repo" "$_ab_git_dir" {ws_q} <<\'ISOLATED_PRUNE_PY\'\n'
            "import fcntl, json, os, sys, uuid\n"
            "from pathlib import Path\n"
            "repo, git_dir, ws = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), Path(sys.argv[3]).resolve()\n"
            "state, sdir = git_dir / 'copilot-venue-plugins', repo / '.github' / 'copilot'\n"
            "receipt_p, settings_p = state / 'ownership.json', sdir / 'settings.local.json'\n"
            "if not state.resolve().is_relative_to(git_dir) or not sdir.resolve().is_relative_to(repo): sys.exit(0)\n"
            "if receipt_p.is_symlink() or settings_p.is_symlink(): sys.exit(0)\n"
            "with open(state / '.venue-plugins.lock', 'a+b') as lf:\n"
            "    fcntl.flock(lf.fileno(), fcntl.LOCK_EX)\n"
            "    if not state.resolve().is_relative_to(git_dir) or not sdir.resolve().is_relative_to(repo): sys.exit(0)\n"
            "    if not receipt_p.is_file() or not settings_p.is_file() or receipt_p.is_symlink() or settings_p.is_symlink(): sys.exit(0)\n"
            "    rec = json.loads(receipt_p.read_text('utf-8'))\n"
            "    data = json.loads(settings_p.read_text('utf-8'))\n"
            "    s_changed = r_changed = False\n"
            "    owned_p, cur_p = dict(rec.get('enabledPlugins', {})), data.get('enabledPlugins')\n"
            "    for k, v in list(owned_p.items()):\n"
            "        if isinstance(cur_p, dict) and k in cur_p and cur_p[k] == v:\n"
            "            cur_p.pop(k); owned_p.pop(k); s_changed = r_changed = True\n"
            "        else:\n"
            "            owned_p.pop(k); r_changed = True\n"
            "    needed = set()\n"
            "    for root in ([repo] if ws == repo else [repo, ws]):\n"
            "        for rel in (('.github','copilot','settings.json'),('.github','copilot','settings.local.json'),('.claude','settings.json'),('.claude','settings.local.json')):\n"
            "            p = root.joinpath(*rel)\n"
            "            doc = data if (root == repo and rel == ('.github','copilot','settings.local.json')) else (json.loads(p.read_text('utf-8')) if p.is_file() else {})\n"
            "            for src, en in (doc.get('enabledPlugins') or {}).items():\n"
            "                if en and '@' in src: needed.add(src.rsplit('@', 1)[1])\n"
            "    owned_m, cur_m = dict(rec.get('extraKnownMarketplaces', {})), data.get('extraKnownMarketplaces')\n"
            "    origins, active = dict(rec.get('marketplaceOrigins', {})), dict(rec.get('marketplaceOriginActive', {}))\n"
            "    for mp, v in list(owned_m.items()):\n"
            "        if not isinstance(cur_m, dict) or mp not in cur_m or cur_m[mp] != v:\n"
            "            owned_m.pop(mp); origins.pop(mp, None); active.pop(mp, None); r_changed = True; continue\n"
            "        if active.get(mp) and mp in origins and origins[mp] is not None:\n"
            "            cur_m[mp] = origins.pop(mp); active.pop(mp, None); owned_m.pop(mp); s_changed = r_changed = True\n"
            "        elif mp not in needed:\n"
            "            cur_m.pop(mp); owned_m.pop(mp); s_changed = r_changed = True\n"
            "    rec['enabledPlugins'], rec['extraKnownMarketplaces'] = owned_p, owned_m\n"
            "    rec['marketplaceOrigins'], rec['marketplaceOriginActive'] = origins, active\n"
            "    writes = (((settings_p, data), (receipt_p, rec)) if s_changed else (((receipt_p, rec),) if r_changed else ()))\n"
            "    for p, obj in writes:\n"
            "            tmp = p.parent / f'.{p.name}.{uuid.uuid4().hex}.tmp'\n"
            "            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)\n"
            "            try:\n"
            "                with os.fdopen(fd, 'w', encoding='utf-8') as fh:\n"
            "                    fh.write(json.dumps(obj, indent=2) + '\\n')\n"
            "                os.replace(str(tmp), str(p))\n"
            "            except BaseException:\n"
            "                try: os.unlink(str(tmp))\n"
            "                except OSError: pass\n"
            "                raise\n"
            "ISOLATED_PRUNE_PY\n"
            "fi\n"
        )
        rc, _output, error = await transport.run(
            "bash -ls", input_bytes=script.encode(), timeout=180,
        )
        if rc:
            raise RuntimeError(f"Isolated venue plugin cleanup failed: {error.strip()}")
        return []
    codespace = getattr(transport, "boundary", None) == "codespace"
    plan = await venue_plugin_plan(
        target, caller=caller, controller_cwd=controller_cwd,
        codespace=codespace, layered_related=not codespace, plugin_policy=effective_policy,
    )
    environment = f". {shlex.quote(remote_env)};\n" if remote_env else ""
    script = environment + prelude + "\n" + guard_line + build_prepare_script(plan, workspace)
    rc, output, error = await transport.run(
        "bash -ls", input_bytes=script.encode(), timeout=600,
    )
    if rc:
        raise RuntimeError(f"Required venue plugin preparation failed: {error.strip()}")
    return parse_prepared(output)


class _DriverExecPluginTransport:
    boundary = "container"

    def __init__(
        self, prefix: list[str], environment: dict[str, str | None] | None,
    ) -> None:
        self._prefix = prefix
        self._environment = environment

    async def run(
        self, command: str, *, input_bytes: bytes | None = None, timeout: float = 600,
    ) -> tuple[int, str, str]:
        from .session_host.container_transport import _run_provider

        if self._environment is not None:
            rc, out, err = await _run_provider(
                [*self._prefix, *shlex.split(command)],
                timeout=timeout,
                input_bytes=input_bytes,
                environment=self._environment,
            )
        else:
            rc, out, err = await _run_provider(
                [*self._prefix, *shlex.split(command)],
                timeout=timeout,
                input_bytes=input_bytes,
            )
        return rc, out.decode(errors="replace"), err.decode(errors="replace")


async def prepare_driver_exec_plugins(target: Any) -> list[str]:
    """Stage host-selected plugins inside a trusted driver-exec container before launch."""
    from .session_host.container_transport import _run_provider

    venue = getattr(target, "venue", None)
    if not isinstance(venue, dict) or venue.get("transport") != "driver-exec":
        return []
    if (
        venue.get("security_profile") == "restricted"
        or venue.get("effective_security_profile") == "restricted"
        or venue.get("configured_security_profile") == "restricted"
        or venue.get("observed_security_profile") == "restricted"
    ):
        raise RuntimeError("Restricted venues cannot receive host plugin projection")
    effective_profile = venue.get("effective_security_profile")
    has_seeded = bool(venue.get("related_plugins"))
    if effective_profile is None and not has_seeded:
        return []
    if (
        effective_profile != "trusted"
        or venue.get("security_profile") != "trusted"
        or venue.get("dispatch_only")
        or any(
            key in venue and venue.get(key) != "trusted"
            for key in ("configured_security_profile", "observed_security_profile")
        )
    ):
        raise RuntimeError("Restricted venues cannot receive host plugin projection")
    workspace = venue.get("workspace_folder")
    user = getattr(target, "user", None)
    instance = venue.get("instance_id")
    if (
        not isinstance(workspace, str) or not workspace.strip()
        or not isinstance(user, str) or not user.strip()
        or not isinstance(instance, str) or not instance.strip()
    ):
        raise RuntimeError(
            "Trusted driver-exec plugin staging requires workspace, user, and instance_id"
        )
    fleet = venue.get("fleet")
    name = str(venue.get("target_id") or "").removeprefix("container:")
    binding = venue.get("runtime_proxy")
    environment: dict[str, str | None] | None = None
    if isinstance(binding, dict):
        provider = binding.get("provider_command")
        expected_runtime = binding.get("execution_runtime")
        if (
            not isinstance(provider, list) or not provider
            or any(not isinstance(part, str) or not part for part in provider)
            or not isinstance(expected_runtime, str) or not expected_runtime
            or not isinstance(fleet, str) or not fleet
            or not name
        ):
            raise RuntimeError("Invalid bound runtime proxy for driver-exec plugin staging")
        runtime = [
            *provider, "runtime-proxy", "--fleet", fleet,
            "--member", name, "--expected-runtime", expected_runtime,
        ]
        scope = binding.get("provider_environment")
        if isinstance(scope, dict):
            environment = {**scope, "PYTHONPATH": None, "PYTHONHOME": None}
    else:
        provider = venue.get("provider_command")
        if (
            not isinstance(provider, list) or not provider
            or any(not isinstance(part, str) or not part for part in provider)
        ):
            raise RuntimeError(
                "Trusted driver-exec venue lacks an attributed runtime proxy for plugin staging"
            )
        runtime = [
            *provider, "runtime-proxy",
            *(["--fleet", fleet] if isinstance(fleet, str) and fleet else []),
        ]
    transport = _DriverExecPluginTransport(
        [*runtime, "exec", "-i", "-u", user, instance],
        environment,
    )
    effective_policy = venue.get("plugin_policy") or getattr(target, "plugin_policy", None)
    if effective_policy == "isolated":
        return await prepare_venue_plugins(
            venue, transport, workspace, caller=target, plugin_policy="isolated",
        )
    capabilities = venue.get("capabilities")
    stage_credentials = isinstance(capabilities, dict) and bool(capabilities.get("host_credentials"))
    supports_env_staging = isinstance(capabilities, dict) and bool(
        capabilities.get("driver_exec_env_staging")
    )
    plan = await venue_plugin_plan(
        venue, caller=target, codespace=False, layered_related=True,
    )
    has_plugins = bool(plan.get("plugins"))
    if stage_credentials and not supports_env_staging:
        if has_plugins:
            raise RuntimeError(
                "Container provider does not support driver-exec credential staging "
                "for host plugin projection"
            )
        return []
    if not has_plugins:
        # Preserve empty-selection launches in ordinary non-Git workspaces;
        # only run full preparation / reconciliation inside an actual Git checkout.
        git_rc, _git_out, _git_err = await transport.run(
            f"git -C {shlex.quote(workspace)} rev-parse --show-toplevel",
            timeout=30,
        )
        if git_rc:
            return []
    remote_env: str | None = None
    if stage_credentials and supports_env_staging:
        rc, out, err = await (
            _run_provider([*runtime, "stage-env", instance, user], timeout=90, environment=environment)
            if environment is not None
            else _run_provider([*runtime, "stage-env", instance, user], timeout=90)
        )
        if rc:
            raise RuntimeError(
                "Trusted driver-exec credential staging failed: "
                + (err.decode(errors="replace").strip() or f"exit {rc}")
            )
        try:
            payload = json.loads(out.decode(errors="replace"))
        except ValueError as exc:
            raise RuntimeError("Trusted driver-exec credential staging returned invalid JSON") from exc
        raw_env = payload.get("remote_env") if isinstance(payload, dict) else None
        if raw_env is not None and not isinstance(raw_env, str):
            raise RuntimeError("Trusted driver-exec credential staging returned invalid remote_env")
        remote_env = raw_env
    try:
        env_prefix = f". {shlex.quote(remote_env)};\n" if remote_env else ""
        script = env_prefix + build_prepare_script(plan, workspace)
        rc, output, error = await transport.run(
            "bash -ls", input_bytes=script.encode(), timeout=600,
        )
        if rc:
            raise RuntimeError(f"Required venue plugin preparation failed: {error.strip()}")
        return parse_prepared(output)
    finally:
        if remote_env:
            rc, _out, err = await (
                _run_provider(
                    [*runtime, "cleanup-env", instance, user, remote_env],
                    timeout=90, environment=environment,
                )
                if environment is not None
                else _run_provider(
                    [*runtime, "cleanup-env", instance, user, remote_env],
                    timeout=90,
                )
            )
            if rc:
                logging.getLogger("agent-bridge").warning(
                    "Driver-exec plugin env cleanup failed for %s: %s",
                    instance, err.decode(errors="replace").strip(),
                )
