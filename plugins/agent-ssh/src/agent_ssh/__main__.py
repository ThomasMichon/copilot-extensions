"""CLI entry point for agent-ssh.

Subcommands:
  doctor         Audit managed OpenSSH fragments without changing them.
  emit-profile   Render/write a managed SSH profile fragment.
  gateway-profile Emit named peer routes through an existing Gateway SSH alias.
  explore        Introspect a reachable SSH target (repos, runtimes, agents).
  mesh-status    Render the calling repo's SSH machine mesh from machines.yaml.
  refresh-mesh   Refresh legacy dtssh or an explicitly supplied direct registry.
  setup          Plan/apply the local machine's SSH driver setup (ssh.driver).
  status         Report the local machine's SSH driver status (read-only).
  verify         Probe machine-name SSH reachability using the active profile.
  version        Show package version.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import cast

from . import explore as explore_mod
from . import fragment_registry, host_restore, ssh_profile
from . import mesh as mesh_mod
from . import mesh_refresh as mesh_refresh_mod
from . import probe as probe_mod
from .probe import probe_alias


def _cmd_driver(args: argparse.Namespace) -> int:
    from . import driver

    result = driver.run(
        driver.Request(
            verb=args.command,
            apply=getattr(args, "apply", False),
            interactive=getattr(args, "interactive", False),
            machine=args.machine,
            machines=args.machines,
            module=args.module,
        )
    )
    raw_fmt = getattr(args, "out_format", None)
    if raw_fmt is not None:
        from .cli_convergence import emit_driver_result_payload

        emit_driver_result_payload(result, raw_fmt=raw_fmt)
        return driver.exit_code(result)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(driver.render_human(result, args.command))
    return driver.exit_code(result)


def _cmd_emit_profile(args: argparse.Namespace) -> int:
    if not ssh_profile.valid_write_mode(args):
        print("[FAIL] targeted predecessor checks apply only to targeted writes", file=sys.stderr)
        return 2
    try:
        cfg = ssh_profile.load_file(args.config)
        resolved_module, stamped_module = ssh_profile.resolve_module_arg(args.module)
        module = ssh_profile.load_file(resolved_module)
    except (OSError, ValueError) as exc:
        print(f"[FAIL] invalid profile sources: {exc}", file=sys.stderr)
        return 2
    module_name = module.get("module")
    if not isinstance(module_name, str) or not ssh_profile.is_valid_transport(module_name):
        print("[FAIL] module.yaml has an invalid 'module' name", file=sys.stderr)
        return 2
    if cfg.get("transport") != module_name:
        print(
            "[FAIL] registry 'transport' must match module.yaml 'module'",
            file=sys.stderr,
        )
        return 2

    try:
        if args.print:
            sys.stdout.write(
                ssh_profile.render_fragment(
                    cfg,
                    module,
                    registry_path=args.config.resolve(strict=True),
                    module_path=stamped_module,
                )
            )
            return 0

        frag = ssh_profile.write_fragment(
            cfg,
            module,
            config_d=args.config_d,
            ssh_config=args.ssh_config,
            registry_path=args.config.resolve(strict=True),
            module_path=stamped_module,
            target=args.target,
            previous_registry=args.previous_registry,
        )
    except (OSError, KeyError, TypeError, ValueError) as exc:
        print(f"[FAIL] cannot render managed SSH fragment: {exc}", file=sys.stderr)
        return 2
    fragment_registry.FragmentRegistry(args.config_d).refresh()
    print(f"[OK] wrote {len(cfg.get('machines', []))} host block(s) to {frag}")
    return 0


_VERIFY_MAX_WORKERS = 16
_RECENT_PROFILE_WINDOW_NS = 120 * 1_000_000_000


def _recent_profile_note(
    report: object,
    alias: str,
    *,
    now_ns: int | None = None,
) -> str:
    """Note when the alias's managed fragment was generated very recently."""
    entries = getattr(report, "entries", None)
    if not isinstance(entries, Mapping):
        return ""
    folded = alias.casefold()
    newest_ns: int | None = None
    for fragment in entries.values():
        aliases = getattr(fragment, "aliases", ())
        if not any(isinstance(item, str) and item.casefold() == folded for item in aliases):
            continue
        identity = getattr(fragment, "file_identity", None)
        modified_ns = getattr(identity, "modified_ns", None)
        if isinstance(modified_ns, int) and (newest_ns is None or modified_ns > newest_ns):
            newest_ns = modified_ns
    if newest_ns is None:
        return ""
    current_ns = time.time_ns() if now_ns is None else now_ns
    age_ns = current_ns - newest_ns
    if age_ns < 0 or age_ns > _RECENT_PROFILE_WINDOW_NS:
        return ""
    age_seconds = age_ns // 1_000_000_000
    if age_seconds == 0:
        return "profile generated <1s ago"
    return f"profile generated {age_seconds}s ago"


def _format_unreachable(
    name: str,
    result: probe_mod.ProbeResult,
    *,
    profile_note: str = "",
) -> str:
    details: list[str] = []
    if result.reason:
        details.append(result.reason)
    if result.attempts > 1:
        details.append(f"after {result.attempts} attempts")
    if profile_note:
        details.append(profile_note)
    if details:
        return f"[FAIL] {name} unreachable: {'; '.join(details)}"
    return f"[FAIL] {name} unreachable"


def _cmd_verify(args: argparse.Namespace) -> int:
    if not args.names:
        print("agent-ssh verify: at least one host name is required", file=sys.stderr)
        return 2
    if args.timeout <= 0:
        print("agent-ssh verify: --timeout must be > 0", file=sys.stderr)
        return 2
    retries: int = getattr(args, "retries", probe_mod.DEFAULT_VERIFY_RETRIES)
    if retries < 0:
        print("agent-ssh verify: --retries must be >= 0", file=sys.stderr)
        return 2
    report = fragment_registry.FragmentRegistry(args.config_d).refresh()
    names: list[str] = list(args.names)
    permitted: list[bool] = [report.permits_probe(name) for name in names]
    probe_indices = [idx for idx, ok in enumerate(permitted) if ok]
    probe_results: dict[int, probe_mod.ProbeResult] = {}
    custom_probe_alias = probe_alias is not probe_mod.probe_alias
    custom_probe_aliases = probe_mod.probe_aliases is not probe_mod._ORIG_PROBE_ALIASES
    if len(probe_indices) == 1:
        idx = probe_indices[0]
        if custom_probe_alias:
            probe_results[idx] = probe_mod.ProbeResult(
                reachable=bool(probe_alias(names[idx], args.timeout))
            )
        else:
            probe_results[idx] = probe_mod.probe_alias_detail(
                names[idx], args.timeout, retries=retries
            )
    elif len(probe_indices) > 1:
        worker_count = min(len(probe_indices), _VERIFY_MAX_WORKERS)
        use_async_batch = not custom_probe_alias and probe_mod.supports_async_batch()
        if use_async_batch and custom_probe_aliases:
            ordered_bools = probe_mod.probe_aliases(
                [names[idx] for idx in probe_indices],
                args.timeout,
                max_workers=worker_count,
            )
            for idx, reachable in zip(probe_indices, ordered_bools, strict=True):
                probe_results[idx] = probe_mod.ProbeResult(reachable=bool(reachable))
        elif use_async_batch:
            ordered_details = probe_mod.probe_aliases_detail(
                [names[idx] for idx in probe_indices],
                args.timeout,
                max_workers=worker_count,
                retries=retries,
            )
            for idx, detail in zip(probe_indices, ordered_details, strict=True):
                probe_results[idx] = detail
        else:
            cancel_event = threading.Event()

            def _run_probe(alias: str) -> probe_mod.ProbeResult:
                if cancel_event.is_set():
                    return probe_mod.ProbeResult(reachable=False)
                if custom_probe_alias:
                    return probe_mod.ProbeResult(reachable=bool(probe_alias(alias, args.timeout)))
                return probe_mod.probe_alias_detail(alias, args.timeout, retries=retries)

            pool = ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="ssh-verify")
            interrupted = False
            try:
                futures: list[tuple[int, Future[probe_mod.ProbeResult]]] = [
                    (idx, pool.submit(_run_probe, names[idx]))
                    for idx in probe_indices
                ]
                for idx, future in futures:
                    probe_results[idx] = future.result()
            except BaseException:
                interrupted = True
                cancel_event.set()
                pool.shutdown(wait=False, cancel_futures=True)
                raise
            finally:
                if not interrupted:
                    pool.shutdown(wait=True)
    rc = 0
    for idx, name in enumerate(names):
        if not permitted[idx]:
            print(
                f"[FAIL] {name} is not permitted by current managed-profile evidence; "
                "run `agent-ssh doctor`"
            )
            rc = 1
            continue
        result = probe_results[idx]
        if result.reachable:
            print(f"[OK]   {name} reachable")
        else:
            profile_note = _recent_profile_note(report, name)
            print(_format_unreachable(name, result, profile_note=profile_note))
            rc = 1
    return rc


def _cmd_fleet_targets(args: argparse.Namespace) -> int:
    import yaml

    from . import fleet

    try:
        snapshot = fleet.describe(
            args.registry, args.module,
            provider_instance=args.provider_instance, selected=args.target,
        )
        from fleet_contracts import encode_json

        print(encode_json(snapshot.to_dict()).decode("utf-8"))
    except (OSError, UnicodeError, ValueError, TypeError, KeyError) as exc:
        print(f"[FAIL] cannot describe static fleet targets: {exc}", file=sys.stderr)
        return 2
    except yaml.YAMLError:
        print("[FAIL] cannot describe static fleet targets: invalid source YAML", file=sys.stderr)
        return 2
    return 0


def _cmd_explore(args: argparse.Namespace) -> int:
    raw_fmt = getattr(args, "out_format", None)
    report = fragment_registry.FragmentRegistry(args.config_d).refresh()
    if not report.permits_probe(args.target):
        result = explore_mod.ExploreResult(
            target=args.target,
            reachable=False,
            error=(
                "target is not permitted by current managed-profile evidence; "
                "run `agent-ssh doctor`"
            ),
        )
        if raw_fmt is not None:
            from .cli_convergence import emit_formatted_payload

            emit_formatted_payload(
                result.to_dict(), raw_fmt=raw_fmt, columns=("target", "reachable", "error")
            )
            return 1
        if args.json:
            print(json.dumps(result.to_dict(), indent=2))
        else:
            print(explore_mod.format_report(result))
        return 1
    result = explore_mod.explore(args.target, timeout=args.timeout)
    if raw_fmt is not None:
        from .cli_convergence import emit_formatted_payload

        emit_formatted_payload(
            result.to_dict(),
            raw_fmt=raw_fmt,
            columns=("target", "reachable", "os", "repos", "error"),
        )
        return 0 if result.reachable else 1
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(explore_mod.format_report(result))
    return 0 if result.reachable else 1


def _cmd_mesh_status(args: argparse.Namespace) -> int:
    raw_fmt = getattr(args, "out_format", None)
    fragment_registry.FragmentRegistry(args.config_d).refresh()
    path = args.path
    try:
        if path is None:
            path = mesh_mod.find_machines_file()
        if path is not None:
            mesh = mesh_mod.load_mesh(
                Path(path), strict=True, preferences=args.path is None,
            )
    except (OSError, UnicodeError, ValueError) as exc:
        msg = f"cannot load mesh source: {exc}"
        if args.json or raw_fmt == "json":
            print(json.dumps({"error": msg, "source": str(path) if path is not None else ""}))
        else:
            print(f"agent-ssh mesh-status: {msg}", file=sys.stderr)
        return 1
    if path is None:
        msg = "no machines.yaml found for this repo"
        if raw_fmt is not None:
            from .cli_convergence import emit_formatted_payload

            emit_formatted_payload(
                {"project": "", "source": "", "machines": []},
                raw_fmt=raw_fmt,
                list_key="machines",
                columns=("key", "role", "hostname", "ssh_ready"),
            )
            return 0
        if args.json:
            print(json.dumps({"project": "", "source": "", "machines": []}))
        elif args.summary:
            print(msg)
        else:
            print(f"agent-ssh mesh-status: {msg}")
        return 0
    if raw_fmt is not None:
        from .cli_convergence import emit_formatted_payload

        emit_formatted_payload(
            mesh.to_dict(),
            raw_fmt=raw_fmt,
            list_key="machines",
            columns=("key", "role", "hostname", "ssh_ready"),
        )
        return 0
    if args.json:
        print(json.dumps(mesh.to_dict(), indent=2))
    elif args.summary:
        print(mesh_mod.summary_line(mesh))
    else:
        print(mesh_mod.format_report(mesh))
    return 0


def _cmd_refresh_mesh(args: argparse.Namespace) -> int:
    if args.direct_registry is not None:
        from .direct_refresh import run

        return run(args)
    if args.apply or args.ssh_config is not None:
        print("[FAIL] --apply and --ssh-config require --direct-registry", file=sys.stderr)
        return 2
    result = mesh_refresh_mod.refresh_mesh(
        machines_yaml=args.path,
        config_d=args.config_d,
        verify_timeout=args.timeout,
    )
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
        return 0 if result.ok else 1
    print(f"agent-ssh refresh-mesh: {result.detail}")
    for alias in result.aliases:
        status = "OK" if alias.reachable else "FAIL"
        print(f"  [{status}] {alias.alias}")
    return 0 if result.ok else 1


def _cmd_doctor(args: argparse.Namespace) -> int:
    raw_fmt = getattr(args, "out_format", None)
    report = fragment_registry.scan_fragment_registry(args.config_d)
    shadow_findings = fragment_registry.find_shadowed_aliases(report, args.ssh_config)
    if raw_fmt is not None:
        from .cli_convergence import emit_formatted_payload

        doc_payload = fragment_registry.doctor_payload(
            report, args.config_d, ssh_config=args.ssh_config
        )
        emit_formatted_payload(
            doc_payload,
            raw_fmt=raw_fmt,
            list_key="findings",
            columns=("status", "reason", "entry", "detail", "remedy"),
        )
        return 1 if (report.findings or shadow_findings) else 0
    if args.json:
        print(
            json.dumps(
                fragment_registry.doctor_payload(
                    report, args.config_d, ssh_config=args.ssh_config
                ),
                indent=2,
            )
        )
    else:
        print(
            fragment_registry.format_doctor(
                report, args.config_d, ssh_config=args.ssh_config
            )
        )
    return 1 if (report.findings or shadow_findings) else 0


def _cmd_restore_host(args: argparse.Namespace) -> int:
    apply = False if args.dry_run else args.apply
    result = host_restore.restore_host(
        args.transport,
        args.alias,
        args.port,
        apply=apply,
    )
    return host_restore.emit_result(result, json_output=args.json)


def _cmd_copilot_config(args: argparse.Namespace) -> int:
    from . import copilot_detach

    if args.action == "set":
        try:
            path = copilot_detach.set_host_workspace(args.target, args.workspace)
        except (ValueError, OSError) as exc:
            print(f"[FAIL] {exc}", file=sys.stderr)
            return 2
        print(f"[OK] set {args.target} workspace to {args.workspace} in {path}")
        return 0

    try:
        raw = copilot_detach._load_copilot_config()
    except (copilot_detach.CopilotConfigError, OSError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 2
    hosts = raw.get("hosts") if isinstance(raw, dict) else None
    if args.json:
        print(json.dumps({"hosts": hosts if isinstance(hosts, dict) else {}}, indent=2))
    elif not isinstance(hosts, dict) or not hosts:
        print("agent-ssh copilot-config: no host workspaces configured")
    else:
        for name in sorted(hosts):
            entry = hosts.get(name)
            workspace = entry.get("workspace") if isinstance(entry, dict) else None
            if isinstance(workspace, str):
                print(f"{name}\t{workspace}")
    return 0


def _cmd_session_snapshot(args: argparse.Namespace) -> int:
    from . import session_snapshot

    value = session_snapshot.capture(path=args.path, config_d=args.config_d)
    print(json.dumps(
        {"additionalContext": session_snapshot.guidance(value)} if args.guidance else value,
        ensure_ascii=True,
    ))
    return 0


def _cmd_generated_profile(args: argparse.Namespace) -> int:
    from .generated_host_profile import run

    return run(args)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-ssh",
        description="Emit and verify machine-name SSH profiles for pluggable transports.",
    )
    parser.add_argument("--version", action="store_true", help="Show version and exit")
    sub = parser.add_subparsers(dest="command")
    snapshot = sub.add_parser(
        "session-snapshot", help="Read declared topology and local profile coverage without probing.",
    )
    snapshot.add_argument("--path", type=Path)
    snapshot.add_argument("--config-d", type=Path)
    snapshot.add_argument("--json", action="store_true")
    snapshot.add_argument("--guidance", action="store_true", help=argparse.SUPPRESS)
    snapshot.set_defaults(func=_cmd_session_snapshot)
    profile = sub.add_parser(
        "export-generated-profile", help="Export a verified direct Host block without probing.",
    )
    profile.add_argument("alias")
    profile.add_argument("--config-d", type=Path)
    profile.add_argument("--json", action="store_true")
    profile.set_defaults(func=_cmd_generated_profile)

    emit = sub.add_parser(
        "emit-profile",
        help="Emit a managed SSH config.d fragment from a transport module and registry.",
    )
    emit.add_argument("config", type=Path, help="Normalized machine registry (YAML/JSON).")
    emit.add_argument(
        "--module",
        type=str,
        required=True,
        help="Transport module.yaml recipe path or durable built-in ref (builtin:<transport>).",
    )
    emit.add_argument("--config-d", type=Path, default=None, help="Override ~/.ssh/config.d.")
    emit.add_argument("--ssh-config", type=Path, default=None, help="Override ~/.ssh/config.")
    emit.add_argument("--print", action="store_true", help="Print the fragment; do not write.")
    ssh_profile.add_guarded_write_options(emit)
    emit.set_defaults(func=_cmd_emit_profile)

    fleet = sub.add_parser(
        "fleet-targets",
        help="Describe explicitly selected static SSH targets without probing or enrolling.",
    )
    fleet.add_argument("registry", type=Path, help="The emitter's normalized machine registry.")
    fleet.add_argument("--module", type=Path, required=True, help="Its owning transport module.")
    fleet.add_argument("--provider-instance", required=True, help="Explicit static-driver identity.")
    fleet.add_argument("--target", action="append", required=True, help="Exact target; repeatable.")
    fleet.set_defaults(func=_cmd_fleet_targets)

    verify = sub.add_parser("verify", help="Probe SSH reachability by host alias.")
    verify.add_argument("--timeout", type=int, default=8, help="SSH ConnectTimeout seconds.")
    verify.add_argument(
        "--retries",
        type=int,
        default=probe_mod.DEFAULT_VERIFY_RETRIES,
        help=(
            "Bounded retry attempts after a transient failure "
            f"(default: {probe_mod.DEFAULT_VERIFY_RETRIES}; 0 disables retries)."
        ),
    )
    verify.add_argument(
        "--config-d",
        type=Path,
        default=None,
        help="Override the managed-fragment audit directory; SSH still uses its active config.",
    )
    verify.add_argument("names", nargs="*", help="Host aliases to probe.")
    verify.set_defaults(func=_cmd_verify)

    from .health_observation import add_parser as add_observation_parser

    add_observation_parser(sub)

    explore = sub.add_parser(
        "explore",
        help="Introspect a reachable SSH target: its checked-out repos + locations, "
        "installed fabric runtimes, and the agents that fall out of them.",
    )
    explore.add_argument("target", help="SSH host alias to introspect (ssh <target>).")
    explore.add_argument(
        "--timeout", type=int, default=10, help="SSH ConnectTimeout seconds."
    )
    explore.add_argument(
        "--json", action="store_true", help="Emit the structured result as JSON."
    )
    explore.add_argument(
        "--config-d",
        type=Path,
        default=None,
        help="Override the managed-fragment audit directory; SSH still uses its active config.",
    )
    explore.set_defaults(func=_cmd_explore)

    mesh = sub.add_parser(
        "mesh-status",
        help="Render the calling repo's SSH machine mesh from machines.yaml "
        "(per-host role, reachability, and aliases). Config-driven, read-only.",
    )
    mesh.add_argument(
        "--path",
        type=Path,
        default=None,
        help="Path to a machines.yaml (default: resolve from the current repo).",
    )
    mesh.add_argument(
        "--json", action="store_true", help="Emit the structured mesh as JSON."
    )
    mesh.add_argument(
        "--summary", action="store_true", help="Print a one-line summary only."
    )
    mesh.add_argument(
        "--config-d",
        type=Path,
        default=None,
        help="Override the managed-fragment audit directory only.",
    )
    mesh.set_defaults(func=_cmd_mesh_status)

    refresh_mesh = sub.add_parser(
        "refresh-mesh",
        help="Refresh discovered dtssh routes or preview an explicit direct registry.",
    )
    mesh_source = refresh_mesh.add_mutually_exclusive_group()
    mesh_source.add_argument(
        "--path",
        type=Path,
        default=None,
        help="Path to a machines.yaml (default: resolve from the current repo).",
    )
    mesh_source.add_argument(
        "--direct-registry", type=Path,
        help="Durable normalized direct registry for the current client; preview by default.",
    )
    refresh_mesh.add_argument(
        "--apply", action="store_true", help="Publish the selected direct client fragment.",
    )
    refresh_mesh.add_argument(
        "--ssh-config", type=Path, help="Override the root SSH config for direct publication.",
    )
    refresh_mesh.add_argument(
        "--config-d", type=Path, default=None, help="Override ~/.ssh/config.d."
    )
    refresh_mesh.add_argument(
        "--timeout",
        type=int,
        default=8,
        help="SSH ConnectTimeout seconds for the post-refresh reachability probe.",
    )
    refresh_mesh.add_argument(
        "--json", action="store_true", help="Emit the structured result as JSON."
    )
    refresh_mesh.set_defaults(func=_cmd_refresh_mesh)

    doctor = sub.add_parser(
        "doctor",
        help="Audit managed 50-agent-ssh-* OpenSSH fragments without changing them.",
    )
    doctor.add_argument(
        "--json",
        action="store_true",
        help="Emit exhaustive structured managed-fragment findings.",
    )
    doctor.add_argument("--config-d", type=Path, default=None, help="Override ~/.ssh/config.d.")
    doctor.add_argument(
        "--ssh-config",
        type=Path,
        default=None,
        help="Override ~/.ssh/config (used only to detect alias shadowing).",
    )
    doctor.set_defaults(func=_cmd_doctor)

    restore_host = sub.add_parser(
        "restore-host",
        help="Plan or apply transport-owned host restoration.",
    )
    restore_host.add_argument("--transport", required=True)
    restore_host.add_argument("--alias", required=True)
    restore_host.add_argument("--port", type=int, default=22)
    mode = restore_host.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    restore_host.add_argument("--json", action="store_true")
    restore_host.set_defaults(func=_cmd_restore_host)

    copilot_config = sub.add_parser(
        "copilot-config",
        help="Manage per-host defaults for `agent-ssh copilot`.",
    )
    copilot_config_sub = copilot_config.add_subparsers(dest="action", required=True)
    copilot_config_set = copilot_config_sub.add_parser(
        "set",
        help="Set the default remote workspace for one SSH host alias.",
    )
    copilot_config_set.add_argument("target", help="SSH host alias")
    copilot_config_set.add_argument("--workspace", required=True, help="Absolute POSIX checkout path")
    copilot_config_set.set_defaults(func=_cmd_copilot_config)
    copilot_config_list = copilot_config_sub.add_parser(
        "list",
        help="List configured SSH copilot host workspaces.",
    )
    copilot_config_list.add_argument("--json", action="store_true")
    copilot_config_list.set_defaults(func=_cmd_copilot_config)

    from .gateway_profile import add_parser as add_gateway_parser

    add_gateway_parser(sub)

    from .gateway_provider import add_parser as add_gateway_provider_parser

    cast(
        "Callable[[argparse._SubParsersAction[argparse.ArgumentParser]], None]",
        add_gateway_provider_parser,
    )(sub)

    from .gateway_authorization import add_parser as add_gateway_authorization_parser

    cast(
        "Callable[[argparse._SubParsersAction[argparse.ArgumentParser]], None]",
        add_gateway_authorization_parser,
    )(sub)

    from .copilot_plugins import target_repo
    target_repo_parser = sub.add_parser(
        "namespace-target-repo", help="Print the configured SSH workspace repository for plugin selection.",
    )
    target_repo_parser.add_argument("target")
    target_repo_parser.add_argument("--workspace")
    target_repo_parser.set_defaults(func=target_repo)

    from .copilot_detach import add_copilot_subparser, add_forward_keeper_subparser

    add_copilot_subparser(sub)
    add_forward_keeper_subparser(sub)

    from . import driver_dependencies

    dependencies = sub.add_parser(
        "driver-dependencies", help="Plan or converge selected fleet driver runtime prerequisites.",
    )
    dependencies.add_argument(
        "--project-root", type=Path, action="append",
        help="Repository context; repeat to maintain all active repositories.",
    )
    dependencies.add_argument("--machines", type=Path)
    dependencies.add_argument("--apply", action="store_true")
    dependencies.add_argument("--budget-seconds", type=float, default=None,
                              help="Total end-to-end maintenance budget in seconds (1..7200).")
    dependencies.add_argument("--json", action="store_true")
    dependencies.set_defaults(func=driver_dependencies.command)

    for verb, summary in (
        ("setup", "Plan or apply the local machine's SSH driver setup (machines.yaml ssh.driver)."),
        ("status", "Report the local machine's SSH driver status without changing anything."),
    ):
        driver_parser = sub.add_parser(verb, help=summary)
        if verb == "setup":
            driver_parser.add_argument("--apply", action="store_true", help="Apply instead of plan.")
            driver_parser.add_argument(
                "--interactive",
                action="store_true",
                help="Operator present: run requested auth commands on this console, then re-run setup once.",
            )
        driver_parser.add_argument("--machine", default=None, help="machines.yaml key (default: match local hostname).")
        driver_parser.add_argument("--machines", type=Path, default=None, help="Path to machines.yaml.")
        driver_parser.add_argument("--module", type=Path, default=None, help="Path to the driver's module.yaml.")
        driver_parser.add_argument("--json", action="store_true", help="Emit the agent-ssh.driver-result JSON.")
        driver_parser.set_defaults(func=_cmd_driver)

    sub.add_parser("version", help="Show version")
    from .cli_convergence import augment_ssh_parser

    augment_ssh_parser(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    if (sys.argv[1:] if argv is None else argv) == ["emit-profile", "--describe-contract"]:
        return ssh_profile.describe_contract()
    from .cli_convergence import maybe_handle_dry_run, rewrite_legacy_argv

    argv = rewrite_legacy_argv(argv)
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.version or args.command == "version":
        from . import __version__

        print(f"agent-ssh {__version__}")
        return 0
    dry_rc = maybe_handle_dry_run(args)
    if dry_rc is not None:
        return dry_rc
    if not hasattr(args, "func"):
        parser.print_help()
        return 1
    return cast(Callable[[argparse.Namespace], int], args.func)(args)


if __name__ == "__main__":
    raise SystemExit(main())
