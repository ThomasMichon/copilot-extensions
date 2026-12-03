"""CLI entry point for agent-mcp.

Subcommands:
  bridge <name|--config FILE>   Run the stdio MCP bridge. Multiplexed by default
                                (attach to a resident serve session-host via the
                                thin forwarder, with a direct-bridge fallback);
                                AGENT_MCP_NO_MULTIPLEX runs the classic in-process
                                bridge.
  forward <name|--config FILE>  Thin per-session forwarder: attach to a resident
                                serve session-host and pump stdio<->socket, with a
                                direct-bridge fallback (the #744 multiplexer child).
  session-owner-capabilities    Inspect selected-runtime owner handoff support
                                without starting or attaching an MCP session.
  validate <name|FILE>          Parse + schema-check a bridge config (no run).
  diagnose <name|FILE>          Staged connectivity check: config -> auth ->
                                transport -> handshake -> catalog. Reports
                                exactly which layer failed instead of one
                                opaque top-level error.
  status                        Show prerequisites and available bridges.
  clean-tool-cache               Detect/purge stale-schema entries in the
                                persisted MCP tool-snapshot cache (the runtime
                                only age-expires entries itself, never
                                schema-mismatched ones).
  mcp-health                     Sweep the CLI's own process logs for known
                                MCP-lifecycle warning signals and snapshot
                                the tool-cache staleness ratio. Read-only;
                                meant for periodic health tracking.
  call <bridge> <tool> [args]   One-shot: invoke one upstream tool, print result.
  source-digest <bridge>        Print the keyed effective source fingerprint.
  materialize <bridge>          Project the upstream catalog into a CLI stub fleet.
                                Consults a reachable resident ``serve`` daemon
                                first (it opens/reuses the bridge session as
                                needed, avoiding a redundant fresh upstream
                                spawn); ``--no-serve`` always spawns cold.
  serve                         Resident warmth daemon: keep upstreams warm over a
                                socket. ``--passive``/``--control-port`` are
                                internal seams `cutover` uses to spawn a new
                                generation beside a live one.
  cutover                       Zero-downtime replace the resident `serve` daemon:
                                spawn the installed version beside the running
                                one, health-gate it, flip the client-facing
                                handle, drain the old generation, retire it.

Heavy imports (the bridge tree: config, credential injectors, decorators,
transports, the upstream client, the serve daemon) are deferred into each command
handler rather than imported at module load, so the light paths -- above all
``forward``, spawned once per MCP session -- start a near-empty interpreter.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from collections.abc import Callable, Sequence
from agent_procutil.daemon_instances import daemon_entrypoint

import argparse
import json
import logging
import os
import shutil
import sys
from pathlib import Path
if TYPE_CHECKING:
    from .config import BridgeConfig


def _configure_logging(level: str) -> None:
    # Logs go to stderr -- stdout is the JSON-RPC channel and must stay clean.
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        stream=sys.stderr,
        format="agent-mcp: %(name)s: %(message)s",
    )


# ``bridge`` is now backed by the thin multiplexer forwarder **by default**: the
# per-``(host, server)`` serve session-host + a light per-session forwarder cut
# resident RAM ~20% on a multi-session host (see #744 / examples/multiplexer_ab).
# It always carries a correct inline direct-bridge fallback, and the whole
# multiplexer is opt-out via ``AGENT_MCP_NO_MULTIPLEX`` (run the classic in-process
# bridge), with ``AGENT_MCP_NO_SERVE`` / ``AGENT_MCP_NO_ENSURE_SERVE`` for finer
# control. ``forward.run`` owns that decision, so ``bridge`` simply delegates.


def _cmd_bridge(args: argparse.Namespace) -> int:
    target = args.config or args.name
    if not target:
        print("agent-mcp bridge: a bridge name or --config FILE is required", file=sys.stderr)
        return 2
    from . import forward, owner_handoff
    if owner_handoff.requested(args):
        return owner_handoff.run(target, args)
    return forward.run(target)


def _cmd_forward(args: argparse.Namespace) -> int:
    target = args.config or args.name
    if not target:
        print("agent-mcp forward: a bridge name or --config FILE is required",
              file=sys.stderr)
        return 2
    from . import forward, owner_handoff
    if owner_handoff.requested(args):
        return owner_handoff.run(target, args)
    return forward.run(target, socket_path=args.socket)


def _cmd_validate(args: argparse.Namespace) -> int:
    from .config import ConfigError, load_config
    try:
        cfg = load_config(args.name)
    except ConfigError as exc:
        print(f"INVALID: {exc}", file=sys.stderr)
        return 1
    where = cfg.source_path or args.name
    if cfg.routing is not None:
        targets = "; ".join(
            f"{key}: {target.server.type} -> {target.server.launch_desc} "
            f"(auth: {'+'.join(a.kind for a in target.auths)})"
            for key, target in cfg.routing.targets.items()
        )
        print(f"OK: {where} -- routing selector={cfg.routing.parameter}; "
              f"catalog={cfg.routing.catalog} (discovery only); {targets}; "
              "configuration validated, target connectivity not checked")
        return 0
    auth_desc = "+".join(a.kind for a in cfg.auths)
    print(f"OK: {where} -- {cfg.server.type} -> "
          f"{cfg.server.launch_desc} (auth: {auth_desc})")
    return 0


def _cmd_diagnose(args: argparse.Namespace) -> int:
    import asyncio

    from .diagnose import diagnose
    from .incoming import AdmissionRefused, require_selected

    try:
        require_selected()
    except AdmissionRefused as exc:
        print(f"agent-mcp diagnose: {exc}", file=sys.stderr)
        return 1
    printer = (lambda _line: None) if args.json else print
    report = asyncio.run(
        diagnose(args.name, list_tools=not args.no_tools, printer=printer)
    )
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    return 0 if report.ok else 1


def _cmd_status(_args: argparse.Namespace) -> int:
    from collections import defaultdict

    from . import __version__
    from .config import BRIDGES_DIR, discover_plugin_bridge_candidates
    print(f"agent-mcp {__version__}")
    print("prerequisites:")
    for tool in ("python", "az", "gh", "git"):
        found = shutil.which(tool)
        print(f"  [{'OK ' if found else '-- '}] {tool}: {found or 'not found'}")
    print(f"bridges dir: {BRIDGES_DIR}")
    if BRIDGES_DIR.is_dir():
        files = sorted(
            p for p in BRIDGES_DIR.iterdir()
            if p.suffix.lower() in (".yaml", ".yml", ".json")
        )
        if files:
            for p in files:
                print(f"  - {p.stem} ({p.name})")
        else:
            print("  (no bridge config files)")
    else:
        print("  (directory does not exist yet)")
    plugin_bridges: dict[str, list[Path]] = defaultdict(list)
    for name, path in discover_plugin_bridge_candidates():
        plugin_bridges[name].append(path)
    ambiguous = False
    if plugin_bridges:
        print("plugin-shipped bridges:")
        for name, paths in sorted(plugin_bridges.items()):
            duplicate = len(paths) > 1
            ambiguous = ambiguous or duplicate
            marker = " [AMBIGUOUS]" if duplicate else ""
            print(f"  - {name}{marker}")
            for path in paths:
                provider = f"{path.parents[1].name}@{path.parents[2].name}"
                print(f"      {provider}: {path}")
            if duplicate:
                stale = ", ".join(
                    f"`copilot plugin uninstall "
                    f"{path.parents[1].name}@{path.parents[2].name}`"
                    for path in paths
                )
                print(f"      cleanup candidates: {stale}")
    return 1 if ambiguous else 0


def _cmd_installer_readiness(_args: argparse.Namespace) -> int:
    from .installer_readiness import configured_readiness, emit

    return emit(configured_readiness())


# ---------------------------------------------------------------------------
# clean-tool-cache -- purge stale-schema MCP tool-snapshot cache entries
# ---------------------------------------------------------------------------

def _cmd_clean_tool_cache(args: argparse.Namespace) -> int:
    from . import tool_cache_maintenance as tcm

    cache_dir = tcm.resolve_cache_dir(args.cache_dir)
    if cache_dir is None or not cache_dir.is_dir():
        result = {
            "cache_dir": str(cache_dir) if cache_dir else None,
            "found": False,
            "total_entries": 0,
            "stale_entries": 0,
            "stale_bytes": 0,
            "deleted": 0,
            "applied": args.apply,
        }
        if args.json:
            print(json.dumps(result))
        else:
            print(
                f"No MCP tool-cache directory found"
                f"{f' at {cache_dir}' if cache_dir else ''} -- nothing to do "
                f"(expected on a fresh install, or a machine that has never "
                f"run an MCP-equipped session)."
            )
        return 2

    scanned = tcm.scan(cache_dir)
    stale = scanned.stale_entries
    deleted = 0
    delete_errors: list[str] = []
    if args.apply:
        for e in stale:
            try:
                e.path.unlink()
                deleted += 1
            except OSError as error:
                delete_errors.append(f"{e.path}: {error}")

    if not args.quiet and not args.json:
        print(f"MCP tool cache: {cache_dir}")
        print(f"  {len(scanned.entries)} entr{'y' if len(scanned.entries) == 1 else 'ies'} total")
        for version, count in sorted(scanned.version_counts.items(), key=lambda kv: -kv[1]):
            marker = " (current)" if version == scanned.current_version else " (STALE)"
            print(f"    schemaVersion {version}: {count}{marker}")
        unparseable = [e for e in scanned.entries if e.parse_error]
        if unparseable:
            print(f"    unparseable/malformed: {len(unparseable)} (STALE)")
        stale_bytes = sum(e.size for e in stale)
        print(f"  {len(stale)} stale entr{'y' if len(stale) == 1 else 'ies'} ({stale_bytes:,} bytes)")
        if args.apply:
            print(f"  Deleted {deleted} of {len(stale)} stale entries")
            for delete_error in delete_errors:
                print(f"  \u2717 Failed to delete {delete_error}")
        elif stale:
            print("  Dry run -- pass --apply to actually delete these entries")

    if args.json:
        print(json.dumps({
            "cache_dir": str(cache_dir),
            "found": True,
            "total_entries": len(scanned.entries),
            "current_schema_version": scanned.current_version,
            "schema_version_counts": dict(scanned.version_counts),
            "stale_entries": len(stale),
            "stale_bytes": sum(e.size for e in stale),
            "deleted": deleted,
            "delete_errors": delete_errors,
            "applied": args.apply,
        }))

    if delete_errors:
        return 1
    if stale and not args.apply:
        return 1
    return 0


# ---------------------------------------------------------------------------
# mcp-health -- sweep the CLI's own logs for known MCP-lifecycle signals
# ---------------------------------------------------------------------------

def _cmd_mcp_health(args: argparse.Namespace) -> int:
    from . import mcp_health

    report = mcp_health.health_report(
        log_dir_override=args.log_dir,
        cache_dir_override=args.cache_dir,
        since_hours=None if args.since_hours <= 0 else args.since_hours,
    )

    if not args.quiet and not args.json:
        sweep = report["log_sweep"]
        if sweep.get("found") is False:
            print(f"No Copilot log directory found at {sweep.get('log_dir')} -- nothing to sweep.")
        else:
            window = f"last {args.since_hours}h" if args.since_hours > 0 else "all available history"
            print(f"MCP log sweep: {sweep['log_dir']} ({window})")
            print(f"  {sweep['files_scanned']} file(s), {sweep['lines_scanned']:,} line(s) scanned")
            for name, count in sweep["signal_counts"].items():
                marker = "" if count == 0 else "  <-- "
                print(f"    {name}: {count}{marker}")
                if count and name in sweep["first_seen"]:
                    print(f"        first: {sweep['first_seen'][name]}  last: {sweep['last_seen'][name]}")
        cache = report["tool_cache"]
        if cache.get("found"):
            print(f"Tool cache: {cache['cache_dir']}")
            print(f"  {cache['total_entries']} entries, {cache['stale_entries']} stale "
                  f"({cache['stale_ratio']:.1%}, {cache['stale_bytes']:,} bytes) -- "
                  f"current schema {cache['current_schema_version']}")
        else:
            print(f"No tool cache directory found at {cache.get('cache_dir')}.")

    if args.json:
        print(json.dumps(report))

    return 0


# ---------------------------------------------------------------------------
# call -- one-shot invoke a single upstream tool
# ---------------------------------------------------------------------------

def _extract_args(obj: object, *, where: str) -> dict[str, Any]:
    """Pull the MCP ``arguments`` object out of a parsed request payload.

    Accepts the bare arguments object, or a wrapper ``{"arguments": {...}}``
    (optionally with a ``tool`` key). Returns the arguments mapping.
    """
    if isinstance(obj, dict):
        inner = obj.get("arguments")
        if isinstance(inner, dict):
            return inner
        return obj
    from .config import ConfigError
    raise ConfigError(f"{where}: expected a JSON object, got {type(obj).__name__}")


def _resolve_arguments(inline: str | None, request_file: str | None,
                       arguments_flag: str | None) -> dict[str, Any]:
    """Resolve the tool ``arguments`` from --arguments / --request-file / inline /
    stdin, in that precedence. Missing everywhere means an empty object."""
    if arguments_flag is not None:
        return _extract_args(json.loads(arguments_flag), where="--arguments")
    if request_file is not None:
        text = Path(request_file).expanduser().read_text(encoding="utf-8")
        if not text.strip():
            return {}
        return _extract_args(json.loads(text), where=f"--request-file {request_file}")
    if inline is not None:
        return _extract_args(json.loads(inline), where="inline arguments")
    if not sys.stdin.isatty():
        text = sys.stdin.read()
        if text.strip():
            return _extract_args(json.loads(text), where="stdin")
    return {}


def _resolve_stub(manifest_path: str, stub: str) -> tuple[str, str]:
    """Read a materialize manifest and resolve ``stub`` -> (bridge_ref, tool)."""
    from .config import ConfigError
    data = json.loads(Path(manifest_path).expanduser().read_text(encoding="utf-8"))
    bridge_ref = data.get("bridge")
    entry = (data.get("tools") or {}).get(stub)
    if not bridge_ref or not isinstance(entry, dict) or "tool" not in entry:
        raise ConfigError(f"manifest {manifest_path}: no stub '{stub}'")
    return str(bridge_ref), str(entry["tool"])


def _emit_call_output(text: str, structured: object | None, is_error: bool,
                      *, tool: str) -> int:
    """Shared stdout/stderr/exit handling for a tool result (cold or serve path)."""
    if is_error:
        sys.stderr.write((text or f"tool '{tool}' reported an error") + "\n")
        return 1
    if text:
        sys.stdout.write(text + ("\n" if not text.endswith("\n") else ""))
    elif structured is not None:
        sys.stdout.write(json.dumps(structured) + "\n")
    return 0


async def _run_call(cfg: BridgeConfig, tool: str, arguments: dict[str, Any]) -> int:
    from .incoming import require_selected
    from .client import (
        OneShotSession,
        result_is_error,
        result_output,
        result_structured,
    )
    require_selected()
    async with OneShotSession(cfg) as sess:
        result = await sess.call_tool(tool, arguments)
    return _emit_call_output(result_output(result), result_structured(result),
                             result_is_error(result), tool=tool)


def _try_serve_call(bridge_ref: str, tool: str, arguments: dict[str, Any],
                    *, no_serve: bool) -> int | None:
    """Attempt the call via a running ``agent-mcp serve`` daemon.

    Returns an exit code when the daemon handled the request (success *or* a
    real upstream/config error), or ``None`` when the daemon is unavailable so
    the caller falls back to the stateless one-shot cold path.
    """
    from . import incoming, ipc
    socket = None if no_serve else ipc.serve_socket_if_available()
    if socket is None:
        return None
    # The daemon's CWD may differ from ours: send an absolute bridge path so it
    # resolves the same config (a bridge *name* passes through unchanged).
    ref = bridge_ref
    try:
        p = Path(bridge_ref)
        if p.exists():
            ref = str(p.resolve())
    except OSError:
        pass
    import asyncio
    try:
        resp = asyncio.run(ipc.call_via_socket(socket, ref, tool, arguments))
    except (incoming.AdmissionRefused, incoming.OutcomeUnknown) as exc:
        print(f"agent-mcp call: {exc}", file=sys.stderr)
        return 1
    except OSError:
        return None  # socket vanished/refused -> fall back to cold path
    if not resp.get("ok"):
        print(f"agent-mcp call: {resp.get('error', 'serve error')}", file=sys.stderr)
        return 1
    return _emit_call_output(resp.get("content") or "", resp.get("structured"),
                             bool(resp.get("isError")), tool=tool)


def _cmd_call(args: argparse.Namespace) -> int:
    from .client import UpstreamError
    from .config import ConfigError, load_config
    from .incoming import AdmissionRefused
    try:
        if args.stub:
            if not args.manifest:
                print("agent-mcp call: --stub requires --manifest", file=sys.stderr)
                return 2
            bridge_ref, tool = _resolve_stub(args.manifest, args.stub)
            inline = args.pos[0] if args.pos else None
        else:
            if len(args.pos) < 2:
                print("agent-mcp call: BRIDGE and TOOL are required "
                      "(or use --manifest/--stub)", file=sys.stderr)
                return 2
            bridge_ref, tool = args.pos[0], args.pos[1]
            inline = args.pos[2] if len(args.pos) > 2 else None
        arguments = _resolve_arguments(inline, args.request_file, args.arguments)
    except ConfigError as exc:
        print(f"agent-mcp: {exc}", file=sys.stderr)
        return 1
    except json.JSONDecodeError as exc:
        print(f"agent-mcp call: invalid JSON arguments: {exc}", file=sys.stderr)
        return 1

    # Fast path: a running serve daemon holds the upstream warm. Falls through
    # to the cold one-shot path when the daemon is absent.
    served = _try_serve_call(bridge_ref, tool, arguments, no_serve=args.no_serve)
    if served is not None:
        return served

    try:
        cfg = load_config(bridge_ref)
    except ConfigError as exc:
        print(f"agent-mcp: {exc}", file=sys.stderr)
        return 1
    import asyncio
    try:
        return asyncio.run(_run_call(cfg, tool, arguments))
    except (UpstreamError, AdmissionRefused) as exc:
        print(f"agent-mcp call: {exc}", file=sys.stderr)
        return 1


# ---------------------------------------------------------------------------
# materialize -- project the upstream catalog into a CLI stub fleet
# ---------------------------------------------------------------------------

async def _run_materialize(cfg: BridgeConfig) -> list[dict[str, Any]]:
    from .client import OneShotSession
    from .incoming import require_selected

    require_selected()
    async with OneShotSession(cfg) as sess:
        return await sess.list_tools()


def _try_serve_materialize(bridge_ref: str, *, no_serve: bool) -> list[dict[str, Any]] | None:
    """Attempt to fetch the upstream tool catalog via a running ``agent-mcp
    serve`` daemon instead of spawning a fresh upstream process.

    Mirrors ``_try_serve_call``'s fast-path/fallback shape: returns the tool
    list (bridge ``tools:`` filter already applied, identical to what the
    cold ``OneShotSession.list_tools()`` path returns) when a warm daemon
    served the request, or ``None`` when no daemon is available so the
    caller falls back to the cold spawn. A daemon-reported error also
    returns ``None`` (not raised) -- materialize's cold path re-derives and
    reports the same failure with its own error handling, so surfacing it
    twice would be redundant and the fallback path is always safe to
    attempt.

    This is the fix for a reproduced failure mode: on a host running many
    concurrent Copilot CLI sessions, an upstream spawned via a package-runner
    shim (e.g. ``bunx``/``npx``) can share a single per-user, per-package
    temp workspace across every concurrent invocation. A fresh materialize
    that always spawns cold contends with every other concurrent spawn for
    that bridge on the same workspace, and can stall for minutes with no
    daemon-warmth fast path to avoid it. Consulting a resident ``serve``
    daemon first means a fleet host that already keeps a bridge warm never
    pays that cost again for materialize.
    """
    from . import ipc
    socket = None if no_serve else ipc.serve_socket_if_available()
    if socket is None:
        return None
    ref = bridge_ref
    try:
        p = Path(bridge_ref)
        if p.exists():
            ref = str(p.resolve())
    except OSError:
        pass
    import asyncio
    try:
        resp = asyncio.run(ipc.list_tools_via_socket(socket, ref))
    except OSError:
        from .incoming import require_selected

        require_selected()
        return None  # socket vanished/refused -> fall back to cold path
    if not isinstance(resp, dict) or not resp.get("ok"):
        # A malformed/skewed daemon could return non-dict JSON in principle;
        # never let request_via_socket's raw parsed value hit resp.get()
        # unguarded, only to crash instead of falling back to the cold path.
        return None  # let the cold path re-derive and report the failure
    tools = resp.get("tools")
    if not isinstance(tools, list):
        # Malformed/corrupted daemon reply (missing field, version skew, a
        # future protocol change) -- never hand plan_tools() a non-list, and
        # never treat this as the upstream's real (empty) catalog. Fall back
        # to the cold path, which re-derives the catalog independently.
        return None
    return tools


def _cmd_materialize(args: argparse.Namespace) -> int:
    import asyncio

    from . import __version__
    from . import materialize as _materialize
    from .client import UpstreamError
    from .config import ConfigError, load_config
    from .incoming import AdmissionRefused
    try:
        cfg = load_config(args.name)
    except ConfigError as exc:
        print(f"agent-mcp: {exc}", file=sys.stderr)
        return 1

    # Fast path: a reachable serve daemon can service this without spawning a
    # redundant fresh upstream process -- it opens/reuses the bridge's warm
    # session as needed, not only when one already exists. Falls through to
    # the cold spawn when no daemon is reachable or it reports an error.
    try:
        tools = _try_serve_materialize(args.name, no_serve=args.no_serve)
    except AdmissionRefused as exc:
        print(f"agent-mcp materialize: {exc}", file=sys.stderr)
        return 1
    if tools is None:
        try:
            tools = asyncio.run(_run_materialize(cfg))
        except (UpstreamError, AdmissionRefused) as exc:
            print(f"agent-mcp materialize: {exc}", file=sys.stderr)
            return 1

    plan = _materialize.plan_tools(tools)
    if not plan:
        print("agent-mcp materialize: upstream advertised no tools", file=sys.stderr)
        return 1

    server = _materialize.server_name_for(cfg, args.server_name)
    dest = Path(args.dest).expanduser() if args.dest else _materialize.default_dest()
    server_dir = dest / server
    bridge_ref = (
        str(cfg.source_path.resolve()) if cfg.source_path else args.name
    )
    _materialize.write_farm(
        server_dir, plan, server=server, bridge_ref=bridge_ref,
        version=__version__, windows=args.windows,
        source_digest=_materialize.bridge_source_digest(cfg),
    )
    if not args.quiet:
        print(f"materialized {len(plan)} tool(s) -> {server_dir}")
        print(f"  bin/  ({len(plan)} stub(s)) -- add to PATH to invoke by name")
        print(f"  doc/  ({len(plan)} sidecar(s))")
        print("  index.md, manifest.json")
    return 0


def _cmd_source_digest(args: argparse.Namespace) -> int:
    from . import materialize as _materialize
    from .config import ConfigError, load_config

    try:
        cfg = load_config(args.name)
        digest = _materialize.bridge_source_digest(cfg)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"agent-mcp source-digest: {exc}", file=sys.stderr)
        return 1
    print(digest)
    return 0


# ---------------------------------------------------------------------------
# serve -- resident warmth daemon
# ---------------------------------------------------------------------------

def _cmd_serve(args: argparse.Namespace) -> int:
    if args.passive and not args.socket:
        # --passive is an internal cutover seam, never a user-facing entry
        # point. Without an explicit generation-specific --socket it would
        # default to the SAME fixed client-facing handle a real active
        # daemon binds -- and since --passive also skips the single-instance
        # lease, it would unlink/bind over that live handle (a POSIX symlink
        # or socket file) with nothing to stop it, causing an avoidable
        # outage. Fail fast rather than let that happen silently.
        print("agent-mcp serve: --passive requires an explicit --socket "
              "(a generation-specific path) -- refusing to default to the "
              "fixed client-facing handle", file=sys.stderr)
        return 2

    from . import ipc

    socket_path = args.socket or str(ipc.default_socket_path())
    # Make it absolute BEFORE the chdir below, in case a caller ever passes a
    # relative --socket -- it must still mean "relative to the caller's cwd",
    # not to the daemon's own (about to change) cwd. Lexically, never
    # dereferenced: the fixed handle is a symlink that cutover repoints, and a
    # host bound to its current target would be pinned to that generation.
    socket_path = os.path.abspath(socket_path)
    return _serve_at_socket(args, socket_path)


@daemon_entrypoint(
    "agent-mcp", source=__file__, purpose="production",
    runtime_root=lambda args, socket_path: os.path.dirname(socket_path),
)
def _serve_at_socket(args: argparse.Namespace, socket_path: str) -> int:
    import asyncio

    from . import __version__, ipc
    from . import serve as _serve

    control_token = os.environ.get("AGENT_MCP_CONTROL_TOKEN") or None

    # Pin the resident daemon's CWD to the stable AGENT_MCP_HOME directory
    # before doing anything else. This process runs for a very long time
    # (days), and every relative-path subprocess it spawns on a caller's
    # behalf (a bridge's `auth.command`, a CLI tool invocation, ...) resolves
    # against ITS cwd, not the caller's -- so whatever transient directory
    # happened to be current when `serve`/`cutover` launched it (a worktree
    # later finalized, an install-time backup dir later cleaned up, ...)
    # becomes a ticking time bomb: once that directory is removed, every
    # relative-path subprocess this daemon spawns fails with ENOENT, silently,
    # for the rest of its (long) life -- confirmed live (private-downstream-repo, the
    # daemon's cwd resolved to a deleted `~/.copilot/.agent-mcp.bak-*`
    # install-backup directory, breaking auth-token minting for every bridge
    # that had not already cached a token, across every session on the host).
    # AGENT_MCP_HOME already always exists (ipc/sockio's own socket lives
    # there) and is never a directory anything else deletes.
    home_dir = ipc.default_home_dir()
    home_dir.mkdir(parents=True, exist_ok=True)
    # Keep lazily imported consumers and child processes on the launch-time
    # selection rather than resolving a relative override again after chdir.
    os.environ["AGENT_MCP_HOME"] = str(home_dir)
    os.chdir(home_dir)

    server = _serve.Server(
        socket_path, idle_timeout=args.idle_timeout,
        passive=args.passive, control_port=args.control_port,
        control_token=control_token, version=__version__,
    )
    mode = "passive (cutover-spawned)" if args.passive else "active"
    print(f"agent-mcp serve: listening on {socket_path} [{mode}] "
          f"(idle-timeout {args.idle_timeout:g}s; Ctrl-C to stop)", file=sys.stderr)
    try:
        asyncio.run(server.serve_forever())
    except KeyboardInterrupt:
        print("agent-mcp serve: stopped", file=sys.stderr)
    return 0


def _cmd_source_setup(_args: argparse.Namespace) -> int:
    from .cutover import source_setup

    print(json.dumps(source_setup()))
    return 0


def _cmd_source_start(_args: argparse.Namespace) -> int:
    from .cutover import source_start

    print(json.dumps(source_start()))
    return 0


def _cmd_cutover(args: argparse.Namespace) -> int:
    """``cutover`` -- zero-downtime replace the resident ``serve`` daemon.

    See docs/patterns/graceful-daemon-cutover.md and agent_mcp.cutover's module
    docstring for the full design; this is a thin CLI dispatch.
    """
    from . import cutover as _cutover
    if args.source_intent:
        print(json.dumps({"wanted": _cutover.source_serving_intent()}))
        return 0
    if args.source_startup:
        result = _cutover.run_source_startup(health_timeout=args.health_timeout)
        print(json.dumps(result))
        return 0 if result.get("ok") else 1
    result = _cutover.run_cutover(
        health_timeout=args.health_timeout, drain_timeout=args.drain_timeout,
        force=args.force, require_live_daemon=args.require_live,
    )
    if args.json:
        print(json.dumps(result))
        return 0 if result.get("ok") else 1
    if result.get("skipped"):
        print(f"agent-mcp cutover: skipped ({result['skipped']})")
        return 0
    if result.get("ok"):
        print(f"agent-mcp cutover: committed -> {result.get('data_socket')}")
        return 0
    print(f"agent-mcp cutover: {result.get('error') or 'failed'}", file=sys.stderr)
    return 1



class _LazyVersionAction(argparse.Action):
    """Print the version and exit, resolving it only when ``--version`` is used.

    A plain ``action="version"`` would read ``__version__`` at parser-build time
    -- i.e. on *every* invocation, including the hot ``forward`` path -- paying
    the importlib.metadata cost the lazy ``__version__`` exists to avoid.
    """

    def __init__(self, option_strings: Sequence[str], dest: str, **kwargs: Any) -> None:
        kwargs.setdefault("nargs", 0)
        kwargs.setdefault("help", "show the version and exit")
        super().__init__(option_strings, dest, **kwargs)

    def __call__(self, parser: argparse.ArgumentParser, namespace: argparse.Namespace, values: str | Sequence[Any] | None, option_string: str | None = None) -> None:
        from . import __version__
        print(f"agent-mcp {__version__}")
        parser.exit()


def build_parser() -> argparse.ArgumentParser:
    from .owner_capabilities import command as owner_capabilities
    from .owner_exec import command as owner_exec
    from .owner_entry import command as owner_entry
    from .owner_handoff import add_arguments as add_owner_arguments

    _h = "bridge name under ~/"
    _h += ".agent-mcp/bridges/"  # marketplace-isolation: allow deployed-runtime-diagnostics
    parser = argparse.ArgumentParser(prog="agent-mcp", description=__doc__)
    parser.add_argument("--version", action=_LazyVersionAction)
    parser.add_argument("--log-level", default="info",
                        help="logging level (debug/info/warning/error)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_bridge = sub.add_parser(
        "bridge", help="run the stdio MCP bridge (multiplexed by default; "
                       "AGENT_MCP_NO_MULTIPLEX for the classic in-process bridge)")
    p_bridge.add_argument("name", nargs="?", help=_h)
    p_bridge.add_argument("--config", help="explicit path to a bridge config file")
    add_owner_arguments(p_bridge)
    p_bridge.set_defaults(func=_cmd_bridge)

    p_forward = sub.add_parser(
        "forward", help="thin per-session forwarder: attach to a resident serve "
                        "session-host and pump stdio<->socket (direct-bridge fallback)")
    p_forward.add_argument("name", nargs="?",
                           help=_h)
    p_forward.add_argument("--config", help="explicit path to a bridge config file")
    p_forward.add_argument("--socket", help="serve socket handle to attach "
                                            "(default: $AGENT_MCP_HOME/serve.sock)")
    add_owner_arguments(p_forward)
    p_forward.set_defaults(func=_cmd_forward)

    sub.add_parser(
        "session-owner-capabilities",
        help="inspect selected-runtime owner handoff support without startup",
    ).set_defaults(func=owner_capabilities)

    p_owner_entry = sub.add_parser(
        "session-owner-entry", help="optional physical owner receiver (internal overlay entry)",
    )
    p_owner_entry.add_argument("request", help="session-only launch request")
    p_owner_entry.set_defaults(func=owner_entry)

    p_owner_exec = sub.add_parser(
        "exec-client", help="opt in selected MCP entries at a native Linux client exec boundary",
    )
    p_owner_exec.add_argument("--mcp-config", required=True, help="explicit MCP entry configuration")
    p_owner_exec.add_argument("--server", action="append", required=True, help="server name to adopt")
    p_owner_exec.add_argument("client", nargs=argparse.REMAINDER, help="native copilot command after --")
    p_owner_exec.set_defaults(func=owner_exec)

    p_validate = sub.add_parser("validate", help="validate a bridge config")
    p_validate.add_argument("name", help="bridge name or path to a config file")
    p_validate.set_defaults(func=_cmd_validate)

    p_diagnose = sub.add_parser(
        "diagnose",
        help="staged connectivity check for one bridge: config -> auth -> "
             "transport -> handshake -> catalog, reporting exactly which "
             "layer failed",
    )
    p_diagnose.add_argument("name", help="bridge name or path to a config file")
    p_diagnose.add_argument("--no-tools", action="store_true",
                            help="stop after a successful handshake -- skip tools/list")
    p_diagnose.add_argument("--json", action="store_true",
                            help="emit a JSON report instead of the staged text progress")
    p_diagnose.set_defaults(func=_cmd_diagnose)

    p_status = sub.add_parser("status", help="show prerequisites and bridges")
    p_status.set_defaults(func=_cmd_status)

    p_readiness = sub.add_parser(
        "installer-readiness",
        help="emit the plugin-owned installer/readiness contract state as JSON",
    )
    p_readiness.set_defaults(func=_cmd_installer_readiness)

    p_clean_cache = sub.add_parser(
        "clean-tool-cache",
        help="detect/purge stale-schema entries in the persisted MCP "
             "tool-snapshot cache (the runtime itself only age-expires "
             "entries, never schema-mismatched ones)",
    )
    p_clean_cache.add_argument("--apply", action="store_true",
                               help="actually delete stale entries (default: report only)")
    p_clean_cache.add_argument("--cache-dir",
                               help="override the auto-detected mcp-tools cache directory")
    p_clean_cache.add_argument("--json", action="store_true",
                               help="emit a JSON summary instead of text")
    p_clean_cache.add_argument("--quiet", action="store_true",
                               help="suppress per-file detail (summary only)")
    p_clean_cache.set_defaults(func=_cmd_clean_tool_cache)

    p_health = sub.add_parser(
        "mcp-health",
        help="sweep the CLI's own process logs for known MCP-lifecycle "
             "warning signals (stale cache rejects, hydration timeouts, "
             "stuck-pending snapshots, explicit failed-retry counts) and "
             "snapshot the tool-cache staleness ratio -- read-only, meant "
             "to be run periodically to track MCP reliability over time",
    )
    p_health.add_argument("--since-hours", type=float, default=24.0,
                          help="only count log lines newer than this many hours ago "
                               "(0 or negative = scan all available log history, "
                               "default: 24)")
    p_health.add_argument("--log-dir",
                          help="override the auto-detected Copilot CLI log directory")
    p_health.add_argument("--cache-dir",
                          help="override the auto-detected mcp-tools cache directory")
    p_health.add_argument("--json", action="store_true",
                          help="emit a JSON report instead of text")
    p_health.add_argument("--quiet", action="store_true",
                          help="suppress the text report (use with --json)")
    p_health.set_defaults(func=_cmd_mcp_health)

    p_call = sub.add_parser(
        "call", help="one-shot: invoke a single upstream tool and print its result")
    p_call.add_argument("pos", nargs="*", metavar="ARG",
                        help="BRIDGE TOOL [INLINE_JSON] (direct form); in --stub "
                             "form, an optional inline JSON arguments object")
    p_call.add_argument("--manifest", help="path to a materialize manifest.json (stub form)")
    p_call.add_argument("--stub", help="stub name to resolve via --manifest")
    p_call.add_argument("--request-file",
                        help="path to a JSON file holding the arguments object")
    p_call.add_argument("--arguments",
                        help="the arguments object as an inline JSON string")
    p_call.add_argument("--no-serve", action="store_true",
                        help="bypass a running 'agent-mcp serve' daemon and use "
                             "the stateless one-shot path directly")
    p_call.set_defaults(func=_cmd_call)

    p_digest = sub.add_parser(
        "source-digest",
        help="print the machine-keyed effective bridge source fingerprint",
    )
    p_digest.add_argument("name", help="bridge name or path to a config file")
    p_digest.set_defaults(func=_cmd_source_digest)

    p_serve = sub.add_parser(
        "serve", help="run the resident warmth daemon (keeps upstreams warm)")
    p_serve.add_argument("--socket", help="unix socket path "
                                          "(default: $AGENT_MCP_HOME/serve.sock)")
    p_serve.add_argument("--idle-timeout", type=float, default=300.0,
                         help="evict a warm session unused this many seconds "
                              "(default: 300)")
    p_serve.add_argument("--passive", action="store_true",
                         help="cutover-spawned: bind --socket without taking "
                              "the home-wide single-instance lease or "
                              "touching the fixed client-facing handle "
                              "(internal seam for `agent-mcp cutover`)")
    p_serve.add_argument("--control-port", type=int, default=None,
                         help="bind the lifecycle control listener on this "
                              "exact port instead of an OS-assigned one "
                              "(internal seam for `agent-mcp cutover`)")
    p_serve.set_defaults(func=_cmd_serve)

    p_cutover = sub.add_parser(
        "cutover",
        help="zero-downtime replace the resident 'serve' daemon (spawn the "
             "installed version beside the running one, health-gate, flip "
             "the client-facing handle, drain, retire)")
    p_cutover.add_argument("--health-timeout", type=float, default=60.0,
                           help="seconds to wait for the new generation to "
                                "answer a control-channel ping (default: 60)")
    p_cutover.add_argument("--drain-timeout", type=float, default=300.0,
                           help="seconds to wait for the old generation to "
                                "reach 0 attached sessions before retiring "
                                "it (default: 300)")
    p_cutover.add_argument("--force", action="store_true",
                           help="compatibility option; never bypasses "
                                "attached-session drain protection")
    p_cutover.add_argument("--require-live", action="store_true",
                           help="installer-safe mode: never start a resident "
                                "daemon that wasn't already running, and skip "
                                "as a no-op if one is already on this exact "
                                "version -- only cuts over a live daemon that "
                                "is genuinely on a different version. Safe to "
                                "call unconditionally on every activation")
    p_cutover.add_argument("--json", action="store_true",
                           help="print the result as JSON")
    source_mode = p_cutover.add_mutually_exclusive_group()
    source_mode.add_argument("--source-intent", action="store_true",
                             help="observe optional serving before Source activation")
    source_mode.add_argument("--source-startup", action="store_true",
                             help="start the selected Source server without controlling its predecessor")
    p_cutover.set_defaults(func=_cmd_cutover)

    sub.add_parser("__source-setup", help=argparse.SUPPRESS).set_defaults(func=_cmd_source_setup)
    sub.add_parser("__source-start", help=argparse.SUPPRESS).set_defaults(func=_cmd_source_start)

    p_mat = sub.add_parser(
        "materialize", help="project an upstream MCP catalog into a CLI stub fleet")
    p_mat.add_argument("name", help="bridge name or path to a config file")
    p_mat.add_argument("--server-name", help="override the server namespace directory")
    p_mat.add_argument("--dest", help="materialization root (default: "
                                      "$AGENT_MCP_HOME/materialized)")
    p_mat.add_argument("--windows", action="store_true",
                       help="emit the Windows .ps1/.cmd shim farm instead of symlinks")
    p_mat.add_argument("--quiet", action="store_true", help="suppress the summary")
    p_mat.add_argument("--no-serve", action="store_true",
                       help="bypass a running 'agent-mcp serve' daemon and always "
                            "spawn the upstream cold to enumerate its catalog")
    p_mat.set_defaults(func=_cmd_materialize)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_logging(args.log_level)
    command: Callable[[argparse.Namespace], int] = args.func
    return command(args)


def console_entry() -> None:
    """Entry point for both the ``python -m agent_mcp`` guard below and the
    installed ``agent-mcp`` console script (`pyproject.toml`'s
    ``[project.scripts]``) -- the generated script wrapper calls this
    directly, bypassing the ``__main__`` guard, so routing both through here
    is required for the shutdown-crash workaround to cover the installed
    command too (including ``agent-mcp bridge --config ...``, the MCP-server
    subprocess Copilot CLI itself spawns and communicates with over stdio).
    """
    from ._shutdown_exit import run_and_exit

    run_and_exit(main)


if __name__ == "__main__":
    console_entry()
