"""Onboard registered harnesses using the executing Manager's released tools."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from importlib import import_module
import io
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
import time
from types import ModuleType
from typing import Any
from machine_transport import (local_execution_platform, machine_name, merge_machines_yaml,
                               parse_machines_yaml, resolve_local_execution_context)

from . import bootstrap_harness as boot
from . import (
    application_footprints, bootstrap_pairing, harness_state, main_marketplace,
    promoted_footprint, registered_suite, runtime_identity, runtime_source_repository,
)
from .config_write_lock import config_write_lock, retained_sidecar_lock
from .onboarding_failure import phase


def _asset(directory: Path, name: str) -> ModuleType:
    directory = directory.resolve(strict=True)
    if not directory.is_relative_to(Path(__file__).resolve().parent / "_runtime_assets"):
        raise ValueError("Onboarding tools must belong to the installed Manager")
    sys.path.insert(0, str(directory))
    module = import_module(name)
    if not module.__file__ or not Path(module.__file__).samefile(directory / (name + ".py")):
        raise ValueError("Foreign onboarding resource")
    return module


def _normalize_remote_once(value: str) -> str:
    _, normalized = boot.repository_remote(value)
    if not normalized.startswith("https://github.com/"):
        normalized = normalized.removesuffix(".git")
    return normalized.casefold()


def _same_remote(
    recorded: object, canonical_expected: str, *, allow_canonical_match: bool = False,
) -> bool:
    """Compare a recorded remote against an already-canonical expected remote.

    Registry entries may already hold the canonical value (including a repo whose
    canonical name ends in ``.git``) OR a raw clone URL with one trailing ``.git``.
    Raw Git origins (``allow_canonical_match=False``) are always normalized once.
    """
    if not isinstance(recorded, str) or not recorded:
        return False
    if allow_canonical_match and recorded.casefold() == canonical_expected.casefold():
        return True
    expected_canonical = (
        canonical_expected
        if canonical_expected.startswith("https://github.com/")
        else canonical_expected.removesuffix(".git")
    ).casefold()
    try:
        recorded_canonical = _normalize_remote_once(recorded)
    except ValueError:
        return False
    return recorded_canonical == expected_canonical


def register_companion(root: Path, name: str, remote: str, checkout: Path) -> None:
    path = root / "registry" / "repos.yaml"
    runtime_source_repository._ordinary(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    platform_key = harness_state._platform_key()
    with boot._registry_publication_lock(root, path.parent), config_write_lock(path):
        if path.exists():
            state = harness_state.repos_registry(
                strict=True, input_roots=harness_state.ProfileInputRoots(path.parent, {}),
            )
        else:
            state = {"repos": {}}
        existing = state["repos"].get(name)
        if existing is not None:
            if (existing.get("class") not in {"knowledge", "worktree"}
                    or not _same_remote(existing.get("remote"), remote, allow_canonical_match=True)
                    or not Path(existing.get(platform_key, "")).samefile(checkout)):
                raise ValueError("Existing companion registration differs from the selected checkout")
            return
        state["repos"][name] = {"class": "knowledge", "remote": remote, platform_key: str(checkout)}
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as out:
            temp = Path(out.name)
            json.dump(state, out, sort_keys=True)
        try:
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def bind_companion(root: Path, project: str, remote: str, checkout: Path, writer: ModuleType) -> Path:
    config = root / "repos" / project / "config.yaml"
    runtime_source_repository._ordinary(config)
    name, remote = boot.repository_remote(remote)
    checkout = boot._anchor(checkout)
    if not _same_remote(boot._git(checkout, "remote", "get-url", "origin"), remote):
        raise ValueError("Knowledge origin changed before binding")

    def registered_checkout() -> Path:
        inputs = harness_state.ProfileInputRoots(root / "registry", {})
        entry = harness_state.repos_registry(strict=True, input_roots=inputs)["repos"].get(name)
        if (not entry or entry.get("class") not in {"worktree", "knowledge"}
                or not _same_remote(entry.get("remote"), remote, allow_canonical_match=True)):
            raise ValueError("Selected knowledge registration changed")
        path = Path(entry[harness_state._platform_key()])
        if not path.is_absolute() or not path.samefile(checkout):
            raise ValueError("Selected knowledge checkout changed")
        return path

    def check_registration() -> None:
        registered_checkout()

    register_companion(root, name, remote, checkout)
    writer.write_binding(config, project, name, preserve=True, precondition=check_registration)
    if harness_state._read_yaml(config, strict=True).get("knowledge_repo") != name:
        raise ValueError("Manager could not read back the selected knowledge binding")
    return registered_checkout()


def composition_enabled(harness: Path, machine_config: Path, project: str) -> bool:
    def read(path: Path) -> dict[str, object]:
        runtime_source_repository._ordinary(path)
        return harness_state._read_yaml(path, strict=True)

    setting: object = True
    for name in (".copilot-extensions/agent-worktrees/config.yaml", ".agent-worktrees/config.yaml", ".agent-worktrees.yaml"):
        path = harness / name
        runtime_source_repository._ordinary(path)
        if path.exists():
            setting = read(path).get("compose_knowledge_plugins", True)
            break
    pointer = os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "").strip()
    if pointer:
        receipt = Path(pointer)
        if not receipt.is_absolute() or len(receipt.parents) < 5:
            raise ValueError("Worktrees composition requires an absolute installation context receipt")
        runtime_source_repository._ordinary(receipt)
        validator = import_module("._installation_context", __package__)
        context = validator.resolve_context(context=receipt, plugin_id="agent-worktrees",
                                            payload_root=os.environ.get("AGENT_WORKTREES_PAYLOAD_ROOT"),
                                            durable_home=receipt.parents[4])
        marketplace = context["marketplaceId"]
        if not isinstance(marketplace, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*--[0-9a-f]{16}", marketplace):
            raise ValueError("Invalid Worktrees marketplace identity")
        path = harness / ".copilot-extensions/agent-worktrees/marketplaces" / marketplace / "config.yaml"
        setting = read(path).get("compose_knowledge_plugins", setting)
    repos = read(machine_config).get("repos", {})
    if not isinstance(repos, dict) or not isinstance(repos.get(project, {}), dict):
        raise ValueError("Invalid machine-local harness settings")
    setting = repos.get(project, {}).get("compose_knowledge_plugins", setting)
    if not isinstance(setting, bool):
        raise ValueError("compose_knowledge_plugins must be a boolean")
    return setting


def compose_checkout(harness: Path, companion: Path, *, enabled: bool = True) -> None:
    overlay = import_module("._runtime_assets.scripts.runtime-source-tools.knowledge_composition.knowledge_overlay", __package__)
    output = harness.resolve() / ".github" / "copilot" / "settings.local.json"
    runtime_source_repository._ordinary(output)
    origin_slug = overlay.prepare_checkout_origin(harness, companion) if enabled else None
    lock = overlay._overlay_lock_target(output).with_suffix(".lock")
    with retained_sidecar_lock(lock, timeout=30):
        if enabled:
            overlay._compose_locked(
                harness, companion, origin_slug=origin_slug,
                read_redirect_yaml=lambda path: harness_state._read_yaml(path, strict=True),
            )
        else:
            overlay.retire_composed_locked(output)


def _resolve_activation_policy(
    app: str, root: Path, project: str, anchor: Path, companion: Path | None, target: str,
) -> str:
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-m", "worktree_manager.onboarding_policy", app,
         str(root), project, str(anchor), str(companion or ""), target],
        executable=sys.executable, check=False, capture_output=True, text=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode:
        detail = (result.stderr or result.stdout or "").strip()
        suffix = f": {detail[-1000:]}" if detail else ""
        raise ValueError(
            f"{app} activation policy could not be resolved "
            f"(exit {result.returncode}){suffix}"
        )
    return result.stdout.strip()


def target_machines(anchor: Path, project_config: Path) -> tuple[str, ...]:
    tables = []
    for path in (anchor / "machines.yaml", anchor / ".agent-worktrees/machines.yaml"):
        runtime_source_repository._ordinary(path)
        tables.append(parse_machines_yaml(harness_state._read_yaml(path, strict=True)))
    entries = merge_machines_yaml(tables[0], tables[1])
    runtime_source_repository._ordinary(project_config)
    configured = harness_state._read_yaml(project_config, strict=True).get("machine")
    context = resolve_local_execution_context(entries, hostname=platform.node(), environment=local_execution_platform(),
                                              configured_machine=configured)
    entry = entries.get(context.customization_key) if context.customization_key else None
    selected = machine_name(entry) if entry and not configured and context.environment != "wsl" else context.execution_machine
    return tuple(dict.fromkeys((selected, context.execution_machine, context.machine)))


def _run_owned_refresh(
    argv: list[str], env: dict[str, str], *, timeout: float = 120.0,
) -> subprocess.CompletedProcess[str] | None:
    """Run an onboarding overlay refresh inside a process-tree-owning runner so timeouts settle children."""
    from agent_procutil.owned_process import OwnedCleanupError, run_installation_owned

    try:
        completed = run_installation_owned(
            argv,
            env=env,
            timeout=timeout,
            max_stdout_bytes=65536,
            max_stderr_bytes=65536,
        )
        return subprocess.CompletedProcess(
            argv, completed.returncode, completed.stdout or "", completed.stderr or "",
        )
    except subprocess.TimeoutExpired:
        return None
    except OwnedCleanupError as error:
        try:
            error.retry_cleanup(deadline=time.monotonic() + 2.0)
        except Exception as retry:
            raise error from retry
        return None
    except (OSError, subprocess.SubprocessError):
        return None


def _warn_user_profile_refresh_issue(result: subprocess.CompletedProcess[str] | None) -> None:
    """Emit an actionable warning when best-effort onboarding user-profile refresh fails or defers."""
    retry_cmd = "agent-worktrees refresh-promoted-overlays --include-user-settings"
    if result is None:
        print(
            f"[onboarding] warning: user-global marketplace refresh timed out or could not launch; "
            f"retry with: {retry_cmd}",
            file=sys.stderr,
        )
        return
    payload: dict[str, Any] | None = None
    try:
        parsed = json.loads((result.stdout or "").strip() or "{}")
        if isinstance(parsed, dict):
            payload = parsed
    except ValueError:
        payload = None
    user_mp = payload.get("user_global_marketplace") if isinstance(payload, dict) else None
    if isinstance(user_mp, dict) and user_mp.get("action") == "skipped_incompatible_installed_plugins":
        names = ", ".join(str(p) for p in user_mp.get("incompatible_plugins", []))
        is_mirror = user_mp.get("incompatible_source") == "mirror"
        src_label = "incompatible mirror plugins" if is_mirror else "incompatible cached plugins"
        remediation = str(
            user_mp.get("remediation")
            or (
                f"refresh main-marketplace from a compatible promoted release and retry with: {retry_cmd}"
                if is_mirror
                else f"update cached plugins and retry with: {retry_cmd}"
            )
        )
        print(
            f"[onboarding] warning: user-global marketplace refresh deferred ({src_label}: {names}); "
            f"{remediation}",
            file=sys.stderr,
        )
        return
    if isinstance(user_mp, dict) and user_mp.get("action") == "skipped_mismatched_mirror_repo":
        remediation = str(
            user_mp.get("remediation")
            or f"sync main-marketplace from this profile's upstream and retry with: {retry_cmd}"
        )
        print(
            f"[onboarding] warning: user-global marketplace refresh deferred (mirror repository mismatch); "
            f"{remediation}",
            file=sys.stderr,
        )
        return
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if result.returncode != 0 or (isinstance(errors, list) and errors):
        detail = ""
        if isinstance(errors, list) and errors:
            detail = "; ".join(str(item.get("error", item)) for item in errors[:2])
        elif result.stderr and result.stderr.strip():
            detail = result.stderr.strip().splitlines()[-1]
        elif isinstance(payload, dict) and payload.get("error"):
            detail = str(payload["error"])
        suffix = f" ({detail})" if detail else f" (exit {result.returncode})"
        print(
            f"[onboarding] warning: user-global marketplace refresh incomplete{suffix}; "
            f"retry with: {retry_cmd}",
            file=sys.stderr,
        )


def _refresh_onboarded_overlays(
    root: Path, *, local_promoted_folder: Path | None, anchors: dict[str, Path],
    deadline: float | None = None,
) -> None:
    """Best-effort pure-schema settings.local.json overlay refresh on onboarded anchors."""
    from . import footprint_migration_services as migration_services
    from ._promoted_user_settings_rollback import resolve_pinned_launcher_with_capability

    home = root.parent if root.name == ".copilot-extensions" else Path.home()
    launcher, pin_root = migration_services.side_launcher(home, "agent-worktrees", "new")
    if launcher is None or not launcher.is_file():
        return
    env = migration_services.side_environment(
        migration_services.scrubbed_environment(), home, "agent-worktrees", "new",
        pin_root=pin_root,
    )
    if local_promoted_folder is not None:
        env[promoted_footprint.OVERRIDE_ENV] = str(local_promoted_folder)
        env.pop(promoted_footprint.OVERRIDE_DISABLE_ENV, None)
    checkout_args = ["refresh-promoted-overlays", "--json"]
    for anchor_path in anchors.values():
        checkout_args.extend(["--checkout", str(anchor_path)])
    exec_launcher = launcher
    reconcile_user_profile = False
    default_root = Path.home() / ".copilot-extensions"
    is_default_root = (
        os.path.normcase(os.path.normpath(str(root.resolve(strict=False))))
        == os.path.normcase(os.path.normpath(str(default_root.resolve(strict=False))))
    )
    if local_promoted_folder is None and is_default_root:
        exec_launcher, supports_user = resolve_pinned_launcher_with_capability(
            launcher, home=home, side="new", env=env,
        )
        reconcile_user_profile = supports_user
    rem_checkout = 120.0 if deadline is None else min(120.0, deadline - time.monotonic())
    if rem_checkout > 0:
        _run_owned_refresh(
            migration_services.launcher_argv(exec_launcher, checkout_args), env,
            timeout=rem_checkout,
        )
    if reconcile_user_profile:
        rem_profile = 120.0 if deadline is None else min(120.0, deadline - time.monotonic())
        if rem_profile <= 0:
            print(
                "[onboarding] warning: user-global marketplace refresh deferred (onboarding deadline reached); "
                "retry with: agent-worktrees refresh-promoted-overlays --include-user-settings",
                file=sys.stderr,
            )
            return
        profile_args = [
            "refresh-promoted-overlays", "--json", "--no-anchors", "--no-worktrees",
            "--include-user-settings",
        ]
        profile_result = _run_owned_refresh(
            migration_services.launcher_argv(exec_launcher, profile_args), env,
            timeout=rem_profile,
        )
        _warn_user_profile_refresh_issue(profile_result)


ONBOARDING_CEILING_S = 7200.0
FINALIZATION_SYNC_BUDGET_S = 300.0


def _inherited_stdio_kwargs() -> dict[str, Any]:
    """Pass real inherited stdio descriptors so Windows CREATE_NO_WINDOW keeps redirected pipes."""
    kwargs: dict[str, Any] = {}
    for name, stream in (("stdout", sys.stdout), ("stderr", sys.stderr)):
        try:
            fd = stream.fileno()
        except (AttributeError, io.UnsupportedOperation, OSError, ValueError):
            fd = None
        if isinstance(fd, int) and fd >= 0:
            kwargs[name] = stream
    return kwargs


def install_prepared(command: list[str], *, timeout: float = 1800.0) -> int:
    setup_env = {k: v for k, v in os.environ.items()
                 if k.upper() not in {"GH_TOKEN", "GITHUB_TOKEN", "ARTIFACT_VERIFY_TOKEN"}}
    setup_env.update(UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never")
    effective_command = (
        list(command)
        if any(arg == "--timeout" or arg.startswith("--timeout=") for arg in command)
        else [*command, "--timeout", str(timeout)]
    )
    return subprocess.run(
        [sys.executable, "-I", "-B", "-m", "worktree_manager.application_footprints", *effective_command],
        executable=sys.executable, env=setup_env, timeout=timeout, check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        **_inherited_stdio_kwargs(),
    ).returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for argument in ("root", "srcroot"):
        parser.add_argument("--" + argument, type=Path, required=True)
    parser.add_argument("--source-checkout", type=Path)
    parser.add_argument("--local-promoted-footprint")
    parser.add_argument("--source-commit", required=True)
    parser.add_argument("--knowledge-repo")
    parser.add_argument("--knowledge-checkout", type=Path)
    parser.add_argument("--project-companion", action="append", nargs=3, default=[])
    parser.add_argument("--stage", action="store_true")
    parser.add_argument("--frozen-seeds", nargs=2, metavar=("MAIN", "DEV"))
    args = parser.parse_args(argv)
    if bool(args.source_checkout) == bool(args.local_promoted_footprint):
        parser.error("Provide exactly one of --source-checkout or --local-promoted-footprint")
    if args.frozen_seeds and args.local_promoted_footprint is not None:
        parser.error("--frozen-seeds cannot be combined with --local-promoted-footprint")
    if args.frozen_seeds and not args.stage:
        parser.error("explicit frozen preparation requires --stage")
    published_applications = application_footprints.install_footprint() == "new"
    root, commit = args.root, args.source_commit
    slot = runtime_identity.running_application_slot()
    if (slot is None or not root.is_absolute() or not re.fullmatch(r"[a-f0-9]{40}", commit)
            or not slot.parent.parent.samefile(root / "apps/worktree-manager")
            or not Path(__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
            or json.loads((slot / "runtime-source.json").read_bytes())["source_commit"] != commit):
        raise ValueError("Onboarding requires the incoming Manager at the registered suite commit")
    onboarding_started = time.monotonic()
    onboarding_ceiling = onboarding_started + ONBOARDING_CEILING_S
    deadline = onboarding_started + 1500
    checkout: Path | None = None
    origin = ""
    local_promoted_folder: Path | None = None
    if args.local_promoted_footprint is not None:
        local_promoted_folder = promoted_footprint.parse_promoted_footprint_path(
            args.local_promoted_footprint, source="--local-promoted-footprint",
        )
    else:
        assert args.source_checkout is not None
        checkout = boot._anchor(args.source_checkout)
        origin = boot._github(boot._git(checkout, "remote", "get-url", "origin"))[1]
        if boot._git(checkout, "rev-parse", "--verify", commit + "^{commit}") != commit:
            raise ValueError("Incoming source commit unavailable")
        if not args.frozen_seeds:
            promoted_footprint.validate_promoted_commit(checkout, commit, deadline=deadline)
    default, anchors = registered_suite.registrations(root)
    selected_pairs: dict[str, tuple[str, Path]] = {}
    for name, url, path in args.project_companion:
        if name not in anchors or name in selected_pairs:
            parser.error("Unknown or duplicate project companion")
        selected_pairs[name] = url, Path(path)
    kit = Path(__file__).resolve().parent / "_runtime_assets/scripts/runtime-source-tools"
    writer = _asset(kit / "plugins/harness-knowledge/skills/binding-knowledge/scripts", "binding_yaml")
    with ExitStack() as lease_stack:
        active_local_folder = local_promoted_folder
        if local_promoted_folder is not None:
            local_fs = _asset(kit / "tools", "_local_promoted_footprint_fs")
            # Acquire the shared rw lease BEFORE initial content validation so a concurrent
            # constant-target mirror cannot cause a torn validation failure.
            if hasattr(local_fs, "hold_footprint_lease"):
                active_local_folder = lease_stack.enter_context(
                    local_fs.hold_footprint_lease(
                        local_promoted_folder, exclusive=False, deadline=deadline,
                    )
                )
            assert active_local_folder is not None
            metadata = promoted_footprint.validate_promoted_directory(
                active_local_folder, deadline=deadline,
            )
            if metadata.get("kind") != "local-promotion":
                raise ValueError(
                    f"Local promoted-footprint onboarding requires kind='local-promotion', "
                    f"got {metadata.get('kind')!r}"
                )
            if metadata["manifest"]["source_commit"] != commit:
                raise ValueError(
                    f"Local promoted-footprint commit {metadata['manifest']['source_commit'][:12]} "
                    f"differs from incoming Manager commit {commit[:12]}"
                )
            raw_gen_dir = metadata["manifest"].get("generation_dir")
            if isinstance(raw_gen_dir, str) and raw_gen_dir:
                active_local_folder = lease_stack.enter_context(
                    local_fs.hold_generation_lease(
                        local_promoted_folder, raw_gen_dir, deadline=deadline,
                    )
                )
                assert active_local_folder is not None
                gen_meta = promoted_footprint.validate_promoted_directory(
                    active_local_folder, deadline=deadline,
                )
                if (
                    gen_meta.get("kind") != "local-promotion"
                    or gen_meta["manifest"]["source_commit"] != commit
                ):
                    raise ValueError("Leased local promoted-footprint generation differs from incoming Manager commit")

        def produce(output: Path, *options: str, phase_deadline: float | None = None) -> None:
            script = (kit / "tools/bootstrap_manager_release.py").resolve(strict=True)
            if not script.is_relative_to(Path(__file__).resolve().parent / "_runtime_assets"):
                raise ValueError("Producer must belong to this Manager")
            if active_local_folder is not None:
                source_args = ["--local-promoted-footprint", str(active_local_folder), "--commit", commit]
            else:
                assert checkout is not None
                source_args = [
                    "--checkout", str(checkout), "--commit", commit, "--repository",
                    origin.removeprefix("https://github.com/"),
                ]
            effective_deadline = deadline if phase_deadline is None else phase_deadline
            subprocess.run(
                [sys.executable, "-I", "-B", "-c",
                 "import runpy,sys;from pathlib import Path;p=Path(sys.argv.pop(1));"
                 "sys.path.insert(0,str(p.parent));runpy.run_path(str(p),run_name='__main__')",
                 str(script), *source_args, "--deadline", str(effective_deadline),
                 "--output", str(output), *options],
                executable=sys.executable, check=True, timeout=max(0.0, effective_deadline - time.monotonic()),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                **_inherited_stdio_kwargs(),
            )
        workspace = Path(lease_stack.enter_context(tempfile.TemporaryDirectory(prefix="ce-suite-")))
        companions: dict[str, Path] = {}
        for project, anchor in anchors.items():
            config = root / "repos" / project / "config.yaml"
            runtime_source_repository._ordinary(config)
            local = harness_state._read_yaml(config, strict=True).get("knowledge_repo")
            if local:
                rows = harness_state.repos_registry(strict=True, input_roots=harness_state.ProfileInputRoots(
                    root / "registry", {}))["repos"]
                entry = rows[local]
                remote = entry["remote"]
                knowledge = Path(entry[harness_state._platform_key()])
            elif project in selected_pairs:
                remote, knowledge = selected_pairs[project]
            elif project == default and args.knowledge_repo and args.knowledge_checkout:
                remote, knowledge = args.knowledge_repo, args.knowledge_checkout
            else:
                continue
            name, remote = boot.repository_remote(remote)
            if local and name != local:
                raise ValueError("Local binding conflicts with repository identity")
            with phase(root, "binding"):
                companions[project] = bind_companion(root, project, remote, knowledge, writer)
        if companions:
            for project, companion in companions.items():
                with phase(root, "composition"):
                    compose_checkout(anchors[project], companion, enabled=composition_enabled(
                        anchors[project], root / "repos" / project / "config.yaml", project))
                if os.environ.get("OneDrive"):
                    with phase(root, "preference"):
                        bootstrap_pairing.remember_bound(
                            root / "repos" / project / "config.yaml",
                            boot._git(anchors[project], "remote", "get-url", "origin"),
                            boot._git(companion, "remote", "get-url", "origin"), Path(os.environ["OneDrive"]),
                            registered_knowledge=companion,
                        )

        roles: dict[tuple[str, str], str] = {}

        def observe(project: str, anchor: Path) -> registered_suite.HarnessPolicy:
            companion = companions.get(project)
            dirs = (anchor, companion) if companion else (anchor,)
            gate = tuple(d / filename for d in dirs if d for filename in ("services.yaml", "external-repos.yaml"))
            machines = target_machines(anchor, root / "repos" / project / "config.yaml")
            target = machines[0]
            fleet = companion / ".copilot-extensions/fleet-manager/config.json" if companion else None
            def activation(app: str) -> str:
                if (project, app) in roles:
                    return roles[project, app]
                roles[project, app] = _resolve_activation_policy(
                    app, root, project, anchor, companion, target,
                )
                return roles[project, app]
            return registered_suite.HarnessPolicy(gate, machines, fleet_config=fleet if fleet and fleet.exists() else None,
                                                  fleet_target=target if fleet and fleet.exists() else None, activation=activation)

        market = workspace / "marketplace"
        print("[onboarding] phase: marketplace", flush=True)
        with phase(root, "marketplace"):
            produce(market, "--marketplace")
        print("[onboarding] phase: roster", flush=True)
        with phase(root, "roster"):
            required = registered_suite.required_applications(anchors, market, commit, observe)
        options = [arg for component in sorted(required) for arg in ("--component", component)]
        if any(roles.get((project, "agent-index")) == "host" for project in required.get("agent-index", [])):
            options.append("--index-host")
        if args.frozen_seeds:
            options.extend(["--frozen-seeds", *args.frozen_seeds])
            if published_applications:
                options.append("--published-applications")
        elif active_local_folder is not None and published_applications:
            options.append("--published-applications")
        from .runtime_source_update import _preparation_budget_seconds

        prep_budget = _preparation_budget_seconds(len(required))
        prep_deadline = min(onboarding_ceiling, max(deadline, time.monotonic() + prep_budget))
        print(
            f"[onboarding] phase: preparation ({len(required)} application(s), budget {int(prep_budget)}s)",
            flush=True,
        )
        with phase(root, "preparation"):
            produce(workspace / "suite", *options, phase_deadline=prep_deadline)
        footprint = workspace / "suite/footprint"
        print("[onboarding] phase: planning", flush=True)
        with phase(root, "planning"):
            plan = registered_suite.registered_plan(
                root, resolve=lambda *_: registered_suite.PreparedSuite(commit, market, footprint), observe=observe)
        command = [str(footprint), "--apps-root", str(root / "apps"), "--apply"]
        for app in plan:
            command.extend(["--app", app.name])
        if args.stage:
            command.append("--stage")
        install_timeout = min(5400.0, max(1800.0, 600.0 + 360.0 * max(1, len(plan))))
        print(f"[onboarding] phase: installation ({len(plan)} application(s))", flush=True)
        try:
            with phase(root, "installation"):
                code = install_prepared(command, timeout=install_timeout)
                if code:
                    raise subprocess.CalledProcessError(code, "application installation")
                if published_applications and not args.stage:
                    if (
                        active_local_folder is None
                        and not args.frozen_seeds
                        and checkout is not None
                        and os.environ.get(promoted_footprint.OVERRIDE_DISABLE_ENV) != "1"
                        and promoted_footprint.resolve_promoted_footprint_override_path(root=root) is None
                    ):
                        sync_deadline = min(onboarding_ceiling, time.monotonic() + FINALIZATION_SYNC_BUDGET_S)
                        try:
                            main_marketplace.sync_main_marketplace_from_checkout(
                                checkout, commit, suite_root=root, deadline=sync_deadline,
                                source_repo=origin or None,
                            )
                        except main_marketplace.MirrorSyncDeferredError as exc:
                            print(f"[onboarding] warning: main-marketplace mirror sync deferred: {exc}", file=sys.stderr)
                    if any(app.name == "agent-worktrees" for app in plan):
                        _refresh_onboarded_overlays(
                            root, local_promoted_folder=local_promoted_folder, anchors=anchors,
                            deadline=onboarding_ceiling,
                        )
        except subprocess.CalledProcessError as error:
            return error.returncode
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
