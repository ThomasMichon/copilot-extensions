"""One remote Session Host preparation barrier for trusted venues."""

from __future__ import annotations

import json
import logging
import os
import shlex
import asyncio
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from plugin_resolve.reflection import (
    build_plan, build_prepare_script, parse_prepared, selection_cli_args, selection_spec,
)
from plugin_resolve.target import requires_repository_binding
from worktree_identity import execution_machine_from_fields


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


def _prune_local_projected_plugins(workspace: str, environment: Mapping[str, str]) -> None:
    """Prune stale projection-owned entries from a reused checkout without touching authored settings."""
    import subprocess
    from agent_procutil import no_window_kwargs
    from plugin_resolve.execution import execution_environment
    from plugin_resolve.registration import (
        _settings_document, atomic_json, checkout_lock, strict_json,
    )

    try:
        ws = Path(workspace).resolve(strict=True)
        if not ws.is_dir():
            return
        merged_env = {**os.environ, **dict(environment)}
        env = execution_environment(merged_env, ws)
        top = subprocess.run(
            ["git", "-C", str(ws), "rev-parse", "--show-toplevel"],
            env=env, check=True, capture_output=True, text=True, **no_window_kwargs(),
        )
        repo = Path(top.stdout.strip()).resolve(strict=True)
        gd = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--absolute-git-dir"],
            env=env, check=True, capture_output=True, text=True, **no_window_kwargs(),
        )
        git_dir = Path(gd.stdout.strip()).resolve(strict=True)
    except (OSError, subprocess.CalledProcessError):
        return
    state_dir = git_dir / "copilot-venue-plugins"
    receipt_path = state_dir / "ownership.json"
    if not receipt_path.is_file() or receipt_path.is_symlink():
        return
    settings_path = repo / ".github" / "copilot" / "settings.local.json"
    with checkout_lock(state_dir):
        if not receipt_path.is_file() or receipt_path.is_symlink() or settings_path.is_symlink():
            return
        receipt = strict_json(receipt_path)
        data = _settings_document(settings_path)
        plugins = data.get("enabledPlugins")
        marketplaces = data.get("extraKnownMarketplaces")
        prior_plugins = dict(receipt.get("enabledPlugins", {}))
        prior_marketplaces = dict(receipt.get("extraKnownMarketplaces", {}))
        changed = False
        if isinstance(plugins, dict):
            for source, value in list(prior_plugins.items()):
                if source in plugins and plugins[source] == value:
                    plugins.pop(source)
                    prior_plugins.pop(source)
                    changed = True
        if isinstance(marketplaces, dict):
            for name, value in list(prior_marketplaces.items()):
                if name in marketplaces and marketplaces[name] == value:
                    marketplaces.pop(name)
                    prior_marketplaces.pop(name)
                    changed = True
        if not changed:
            return
        receipt["enabledPlugins"] = prior_plugins
        receipt["extraKnownMarketplaces"] = prior_marketplaces
        atomic_json(receipt_path, receipt)
        atomic_json(settings_path, data)


async def prepare_local_plugins(
    target: Any, workspace: str, environment: dict[str, str], *,
    prepared_context: dict[str, Any] | None = None,
) -> list[str] | None:
    """Prepare the actual local checkout, retaining no copied local payloads."""
    if getattr(target, "plugin_policy", None) == "isolated":
        await asyncio.to_thread(_prune_local_projected_plugins, workspace, environment)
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

    worker = asyncio.create_task(asyncio.to_thread(prepare_checkout))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        cancelled.set()
        # Cancellation cannot leave a mutating thread behind a failed launch.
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


def with_controller_origin(
    target: Any, origin: str, *, caller_session_id: str | None = None,
) -> Any:
    from dataclasses import replace
    from .spawn_target import REQUEST_OVERRIDES_KEY as _REQUEST_OVERRIDES_KEY

    venue = target.venue or {}
    return replace(target, venue={
        **venue, _REQUEST_OVERRIDES_KEY: {
            **venue.get(_REQUEST_OVERRIDES_KEY, {}), "controller_worktree_origin": origin,
            **({"controller_session_id": caller_session_id} if caller_session_id is not None else {}),
        },
    })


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

    if target.get("security_profile") == "restricted":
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
    if effective_policy == "isolated":
        environment = f". {shlex.quote(remote_env)};\n" if remote_env else ""
        ws_q = shlex.quote(workspace)
        script = (
            f"{environment}{prelude}\n"
            f"_ab_repo=$(git -C {ws_q} rev-parse --show-toplevel 2>/dev/null || true)\n"
            f"_ab_git_dir=$(git -C {ws_q} rev-parse --absolute-git-dir 2>/dev/null || true)\n"
            'if [ -n "$_ab_repo" ] && [ -n "$_ab_git_dir" ] && [ -f "$_ab_git_dir/copilot-venue-plugins/ownership.json" ]; then\n'
            'python3 - "$_ab_repo" "$_ab_git_dir" <<\'ISOLATED_PRUNE_PY\'\n'
            "import fcntl, json, os, sys\n"
            "from pathlib import Path\n"
            "repo, git_dir = Path(sys.argv[1]), Path(sys.argv[2])\n"
            "state = git_dir / 'copilot-venue-plugins'\n"
            "receipt_p, settings_p = state / 'ownership.json', repo / '.github' / 'copilot' / 'settings.local.json'\n"
            "if receipt_p.is_symlink() or settings_p.is_symlink(): sys.exit(0)\n"
            "with open(state / 'lock', 'a+') as lf:\n"
            "    fcntl.flock(lf.fileno(), fcntl.LOCK_EX)\n"
            "    if not receipt_p.is_file() or not settings_p.is_file(): sys.exit(0)\n"
            "    rec = json.loads(receipt_p.read_text('utf-8'))\n"
            "    data = json.loads(settings_p.read_text('utf-8'))\n"
            "    changed = False\n"
            "    for sec in ('enabledPlugins', 'extraKnownMarketplaces'):\n"
            "        owned, cur = dict(rec.get(sec, {})), data.get(sec)\n"
            "        if isinstance(cur, dict):\n"
            "            for k, v in list(owned.items()):\n"
            "                if k in cur and cur[k] == v:\n"
            "                    cur.pop(k); owned.pop(k); changed = True\n"
            "        rec[sec] = owned\n"
            "    if changed:\n"
            "        for p, obj in ((receipt_p, rec), (settings_p, data)):\n"
            "            tmp = p.with_suffix(p.suffix + '.tmp')\n"
            "            tmp.write_text(json.dumps(obj, indent=2) + '\\n', 'utf-8')\n"
            "            os.replace(tmp, p)\n"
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
    script = environment + prelude + "\n" + build_prepare_script(plan, workspace)
    rc, output, error = await transport.run(
        "bash -ls", input_bytes=script.encode(), timeout=600,
    )
    if rc:
        raise RuntimeError(f"Required venue plugin preparation failed: {error.strip()}")
    return parse_prepared(output)
