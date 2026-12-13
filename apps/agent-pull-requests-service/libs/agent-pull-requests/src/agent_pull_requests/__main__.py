"""CLI entry point for agent-pull-requests."""

from __future__ import annotations

from agent_procutil.daemon_instances import DaemonInstanceSpec, daemon_entrypoint

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from agent_procutil import no_window_kwargs

from . import __version__
from .cli_output import render_status as _untyped_render_status, version as _cmd_version
from .github_contract import validate_repo_slug as _validate_repo_slug
from .github_peer import (
    STATUS_QUERY as _STATUS_QUERY,
    WATCH_QUERY as _WATCH_QUERY,
    claimant_subprocess_env as _claimant_subprocess_env,
    clean_gh_text as _clean_gh_text,
    create_pr_args as _create_pr_args,
    create_result_from_output as _create_result_from_output,
    graphql_pr_args as _graphql_pr_args,
    merge_pr_args as _merge_pr_args,
    merge_result_from_output as _merge_result_from_output,
    parse_gh_json as _parse_gh_json,
    reject_ambient_auth_diagnostic as _reject_ambient_auth_diagnostic,
    resolve_strict_github_prefix as _resolve_strict_github_prefix,
    status_from_payload as _status_from_payload,
    validate_claimant_dir as _validate_claimant_dir,
    watch_snapshot_from_payload as _watch_snapshot_from_payload,
)
from .watch_contract import PRSnapshot

if TYPE_CHECKING:
    from .watch_invocation import WatchInvocation

_render_status = cast(Callable[[dict[str, Any]], str], _untyped_render_status)

_WAIT_TERMINAL_STATES = frozenset({"MERGED", "CLOSED"})
_WATCH_HANDLER_DRAIN_TIMEOUT_S = 5.0
_WATCH_RESTART_STOP_TIMEOUT_S = 45.0
_WATCH_INVOCATION: WatchInvocation | None = None


def _agent_worktrees_command() -> str:
    command = shutil.which("agent-worktrees")
    if command:
        return command
    raise RuntimeError(
        "agent-worktrees command not found on PATH; this CLI depends on "
        "'agent-worktrees repos gh --require-account <repo> -- ...' for GitHub auth"
    )


def _github_gh_prefix() -> list[str]:
    return _resolve_strict_github_prefix(
        invocation=_WATCH_INVOCATION,
        command_resolver=_agent_worktrees_command,
    )


def _run_agent_worktrees_gh_raw(
    repo: str, gh_args: list[str], *, timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    command = [
        *_github_gh_prefix(),
        "repos",
        "gh",
        "--require-account",
        repo,
        "--",
        *gh_args,
    ]
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=timeout,
        **no_window_kwargs(),
    )


def _agent_worktrees_prefix() -> list[str]:
    if _WATCH_INVOCATION is None:
        return [_agent_worktrees_command()]
    return _WATCH_INVOCATION.snapshot_peer_prefix()


def _run_agent_worktrees_gh(
    repo: str, gh_args: list[str], *, timeout: float | None = None,
) -> dict[str, Any]:
    proc = _run_agent_worktrees_gh_raw(
        repo, gh_args, **({"timeout": timeout} if timeout is not None else {}),
    )
    _reject_ambient_auth_diagnostic(proc.stderr)
    if proc.returncode != 0:
        _reject_ambient_auth_diagnostic(proc.stdout)
        detail = (proc.stderr or proc.stdout).strip() or "unknown gh failure"
        raise RuntimeError(detail)
    return _parse_gh_json(proc.stdout, stderr=proc.stderr)


def _strip_leading_diagnostic(stdout: str) -> str:
    """Return plain-text gh output after refusing any ambient-auth diagnostic."""
    return _clean_gh_text(stdout)


def _parse_json_tail(stdout: str) -> dict[str, Any]:
    """Parse JSON from gh output after refusing any ambient-auth diagnostic."""
    return _parse_gh_json(stdout)


def _watch_github_snapshot(repo: str, number: int) -> PRSnapshot:
    payload = _run_agent_worktrees_gh(
        repo, _graphql_pr_args(repo, number, _WATCH_QUERY), timeout=20.0,
    )
    return _watch_snapshot_from_payload(repo, number, payload)


def _watch_native_snapshot(repo: str, number: int, command: str) -> PRSnapshot:
    from .watch_provider import fetch_snapshot

    if _WATCH_INVOCATION is None:
        return fetch_snapshot(repo, number, command)
    return fetch_snapshot(repo, number, command, prefix=_agent_worktrees_prefix())


def _github_status(repo: str, number: int) -> dict[str, Any]:
    payload = _run_agent_worktrees_gh(repo, _graphql_pr_args(repo, number, _STATUS_QUERY))
    return _status_from_payload(repo, number, payload)


def _cmd_status(args: argparse.Namespace) -> int:
    if args.worktrees_command is not None:
        return _cmd_native(args)
    try:
        from .master_cli import installation_state_root, status_from_args
        status = status_from_args(args, state_root=installation_state_root(_WATCH_INVOCATION))
        if status is None:
            status = _github_status(args.repo, args.number)
    except (RuntimeError, ValueError, OSError) as exc:
        if args.json:
            print(json.dumps({"error": str(exc), "repo": args.repo, "number": args.number}))
        else:
            print(f"agent-pull-requests: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(status, indent=2, sort_keys=True))
    else:
        print(_render_status(status))
    return 0


def _cmd_native(args: argparse.Namespace) -> int:
    from .native_cli import run

    return run(args, prefix_factory=_agent_worktrees_prefix if _WATCH_INVOCATION is not None else None)


def _run_agent_worktrees_raw(
    argv: list[str], *, cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a plain ``agent-worktrees <argv>`` call (NOT the ``repos gh``
    proxy -- this is agent-worktrees' own claim/identity surface, routed
    through the same-cell governed peer prefix when active)."""
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "check": False,
        **no_window_kwargs(),
    }
    if cwd is not None:
        kwargs["cwd"] = str(cwd)
        kwargs["env"] = _claimant_subprocess_env()
    try:
        prefix = _agent_worktrees_prefix()
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    return subprocess.run([*prefix, *argv], **kwargs)


def _resolve_claimant_worktree_id(*, claimant_dir: Path | None = None) -> str | None:
    """The worktree *claimant_dir* (or CWD when omitted) traces back to, or
    ``None`` if it doesn't trace to any tracked worktree at all -- same
    claimant contract ``agent_worktrees.pr_cli.require_claimant_worktree``
    enforces for ``create-pr``/``pr-watch``/``pr-merge``."""
    try:
        proc = (
            _run_agent_worktrees_raw(["get", "worktree-id"], cwd=claimant_dir)
            if claimant_dir is not None
            else _run_agent_worktrees_raw(["get", "worktree-id"])
        )
    except (RuntimeError, OSError):
        return None
    if proc.returncode != 0:
        return None
    worktree_id = proc.stdout.strip()
    return worktree_id or None


_CLAIMANT_REFUSAL = (
    "agent-pull-requests: this directory isn't a tracked agent-worktrees "
    "worktree, so there's no claimant to own this PR. Run this FROM the "
    "worktree responsible for the work (or pass --claimant-dir <abs-path> "
    "pointing at that tracked worktree) and address the target repo as an "
    "explicit argument -- this works for a repo you have no local checkout "
    "of at all. Do not fall back to a bare `gh pr create` -- that skips the "
    "claim this command journals automatically."
)


def _journal_pr_claim(
    worktree_id: str, url: str, *, note: str, claimant_dir: Path | None = None,
) -> str | None:
    """Best-effort: journal a ``pr``-kind claim for ``url`` onto
    ``worktree_id``'s own ledger. Returns an error string on failure (never
    raises) -- a failed journal must never un-create the PR that already
    exists; the caller surfaces it as a warning instead."""
    argv = ["claims", "add", "pr", url, "--worktree", worktree_id, "--note", note, "--json"]
    try:
        proc = (
            _run_agent_worktrees_raw(argv, cwd=claimant_dir)
            if claimant_dir is not None
            else _run_agent_worktrees_raw(argv)
        )
    except (RuntimeError, OSError) as e:
        return str(e)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or "unknown claims-add failure"
        return detail
    return None


def _github_create(
    repo: str, head: str, base: str | None, title: str, body: str, draft: bool
) -> dict[str, Any]:
    proc = _run_agent_worktrees_gh_raw(repo, _create_pr_args(repo, head, base, title, body, draft))
    _reject_ambient_auth_diagnostic(proc.stdout)
    _reject_ambient_auth_diagnostic(proc.stderr)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or "unknown gh failure"
        raise RuntimeError(detail)
    return _create_result_from_output(repo, head, base, title, draft, proc.stdout, proc.stderr)


def _cmd_create(args: argparse.Namespace) -> int:
    raw_claimant_dir = getattr(args, "claimant_dir", None)
    if args.worktrees_command is not None:
        return _cmd_native(args)
    if (
        any(getattr(args, field, None) for field in ("source_workspace", "expected_head", "body_file"))
        or getattr(args, "config", None) is not None
    ):
        message = "Delegated creation requires an explicit --worktrees-command; no GitHub fallback was attempted."
        print(json.dumps({"error": message, "repo": args.repo})) if args.json else print(message, file=sys.stderr)
        return 2
    claimant_dir: Path | None = None
    if raw_claimant_dir is not None:
        try:
            claimant_dir = _validate_claimant_dir(raw_claimant_dir)
        except ValueError as exc:
            if args.json:
                print(json.dumps({"error": str(exc), "repo": args.repo}))
            else:
                print(f"agent-pull-requests: {exc}", file=sys.stderr)
            return 2
    worktree_id = (
        _resolve_claimant_worktree_id(claimant_dir=claimant_dir)
        if claimant_dir is not None
        else _resolve_claimant_worktree_id()
    )
    if not worktree_id:
        if args.json:
            print(json.dumps({"error": _CLAIMANT_REFUSAL, "repo": args.repo}))
        else:
            print(_CLAIMANT_REFUSAL, file=sys.stderr)
        return 2
    try:
        result = _github_create(args.repo, args.head, args.base, args.title, args.body, args.draft)
    except RuntimeError as exc:
        if args.json:
            print(json.dumps({"error": str(exc), "repo": args.repo}))
        else:
            print(f"agent-pull-requests: {exc}", file=sys.stderr)
        return 1
    claim_note = f"PR #{result['number']} ({result['repo']})"
    claim_error = (
        _journal_pr_claim(worktree_id, result["url"], note=claim_note, claimant_dir=claimant_dir)
        if claimant_dir is not None
        else _journal_pr_claim(worktree_id, result["url"], note=claim_note)
    )
    result["claimed_by"] = worktree_id if claim_error is None else None
    if claim_error:
        result["claim_warning"] = (
            f"PR opened, but claiming it onto worktree {worktree_id!r} failed: "
            f"{claim_error}. Run `agent-worktrees claims add pr {result['url']} "
            f"--worktree {worktree_id}` manually."
        )
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"created:  {result['url']}")
        print(f"repo:     {result['repo']}")
        print(f"number:   #{result['number']}")
        print(f"head/base: {result['head']} -> {result['base'] or '(default)'}")
        if result.get("claimed_by"):
            print(f"claimed:  {result['claimed_by']}")
        elif result.get("claim_warning"):
            print(f"agent-pull-requests: {result['claim_warning']}", file=sys.stderr)
    return 0


def _github_merge(
    repo: str, number: int, method: str, auto: bool, delete_branch: bool
) -> dict[str, Any]:
    proc = _run_agent_worktrees_gh_raw(
        repo, _merge_pr_args(repo, number, method, auto, delete_branch),
    )
    _reject_ambient_auth_diagnostic(proc.stdout)
    _reject_ambient_auth_diagnostic(proc.stderr)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or "unknown gh failure"
        raise RuntimeError(detail)
    return _merge_result_from_output(repo, number, method, auto, proc.stdout, proc.stderr)


def _cmd_merge(args: argparse.Namespace) -> int:
    if args.worktrees_command is not None:
        return _cmd_native(args)
    native_only: list[str] = []
    if getattr(args, "claimant_dir", None) is not None:
        native_only.append("--claimant-dir")
    if getattr(args, "consent", False):
        native_only.append("--consent")
    if getattr(args, "dry_run", False):
        native_only.append("--dry-run")
    if native_only:
        flags = ", ".join(native_only)
        message = (
            f"{flags} on merge requires --worktrees-command; "
            "legacy GitHub merge does not support native claimant, consent, or dry-run modes"
        )
        if args.json:
            print(json.dumps({"error": message, "repo": args.repo, "number": args.number}))
        else:
            print(f"agent-pull-requests: {message}", file=sys.stderr)
        return 2
    try:
        result = _github_merge(args.repo, args.number, args.method, args.auto, args.delete_branch)
    except RuntimeError as exc:
        if args.json:
            print(json.dumps({"error": str(exc), "repo": args.repo, "number": args.number}))
        else:
            print(f"agent-pull-requests: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(result["message"])
    return 0


def _cmd_wait(args: argparse.Namespace) -> int:
    if args.worktrees_command is not None:
        return _cmd_native(args)
    from .master_cli import installation_state_root, resolve_client_for_args, status_from_args

    deadline = time.monotonic() + args.timeout
    status: dict[str, Any] | None = None
    timed_out = False
    try:
        master_client = resolve_client_for_args(
            args, state_root=installation_state_root(_WATCH_INVOCATION),
        )
    except (RuntimeError, ValueError, OSError) as exc:
        if args.json:
            print(json.dumps({"error": str(exc), "repo": args.repo, "number": args.number}))
        else:
            print(f"agent-pull-requests: {exc}", file=sys.stderr)
        return 1
    while True:
        try:
            status = (
                status_from_args(args, client=master_client)
                if master_client is not None else None
            )
            if status is None:
                status = _github_status(args.repo, args.number)
        except (RuntimeError, ValueError, OSError) as exc:
            if args.json:
                print(json.dumps({"error": str(exc), "repo": args.repo, "number": args.number}))
            else:
                print(f"agent-pull-requests: {exc}", file=sys.stderr)
            return 1
        if status["state"] in _WAIT_TERMINAL_STATES:
            break
        if time.monotonic() >= deadline:
            timed_out = True
            break
        time.sleep(args.interval)
    assert status is not None
    if args.json:
        print(json.dumps({**status, "timedOut": timed_out}, indent=2, sort_keys=True))
    else:
        print(_render_status(status))
        print(f"timed out:       {'yes' if timed_out else 'no'}")
    if timed_out:
        return 3
    return 0 if status["state"] == "MERGED" else 1


# ---------------------------------------------------------------------------
# watch -- shared-daemon subscription for a long-poll waiter (#5530-follow-up)
# ---------------------------------------------------------------------------


def _watch_dial() -> tuple[str, int, str] | None:
    if _WATCH_INVOCATION is not None:
        from .watch_entry import dial

        return dial(_WATCH_INVOCATION)
    from .watch_daemon import endpoint_from_rendezvous, read_lock_data

    from single_instance_lease import pid_alive

    data = read_lock_data()
    pid = data.get("pid") if isinstance(data, dict) else None
    if type(pid) is int and pid > 0 and not pid_alive(pid):
        return None
    return endpoint_from_rendezvous(data)


def _watch_boot() -> None:
    """Best-effort: spawn a detached ``agent-pull-requests serve`` if no
    daemon currently answers rendezvous. Windowless on Windows; races with
    another caller doing the same thing are harmless -- only one process
    wins the rendezvous-file write/bind, callers just re-dial.

    Launched through the shared resident-daemon primitive: it runs from the
    plugin's state directory (never the caller's cwd), breaks away from a
    kill-on-close Job around the caller, and appends its stdout/stderr to
    ``watch-daemon.log`` there. A Job that forbids breakaway still starts it
    inside that Job, where it always ran before, as a logged degradation."""
    if _WATCH_INVOCATION is not None:
        from .watch_entry import ensure

        ensure(_WATCH_INVOCATION)
        return
    from agent_procutil import spawn_daemon

    from .watch_daemon import state_dir
    from .watch_transition_active import preflight_watch_state
    from .watch_transition_fresh import has_pending_fresh_bootstrap

    root = state_dir().resolve()
    if not has_pending_fresh_bootstrap(root):
        preflight_watch_state(root)
    root.mkdir(parents=True, exist_ok=True)
    # The child runs from ``root``: a relative override would resolve again there.
    home = "AGENT_PULL_REQUESTS_HOME"
    spawn_daemon(
        [sys.executable, "-m", "agent_pull_requests", "serve"],
        instance=DaemonInstanceSpec("agent-pull-requests", root, Path(__file__).resolve()),
        cwd=root,
        log_path=root / "watch-daemon.log",
        env_overrides={home: str(root)} if os.environ.get(home, "").strip() else None,
        contained_fallback=True,
        display="agent_pull_requests serve",
    )


def _watch_request(
    kind: str, payload: dict[str, Any], *, boot_wait_s: float = 6.0, boot: bool = True
) -> dict[str, Any]:
    if _WATCH_INVOCATION is not None:
        from .watch_entry import call

        return call(_WATCH_INVOCATION, kind, payload, boot=boot)
    from work_coalescing_singleton import call_with_fallback
    import uuid

    def _fallback() -> dict[str, Any]:
        result: dict[str, Any] = {
            "error": "no watch daemon reachable and no inline fallback for this kind",
        }
        if kind == "register":
            result["ambiguous_registration"] = True
        elif kind == "unregister":
            result["ambiguous_cancellation"] = True
        return result

    return call_with_fallback(
        dial=_watch_dial,
        boot=_watch_boot if boot else None,
        boot_wait_s=boot_wait_s,
        kind=kind,
        key=(
            uuid.uuid4().hex if kind in ("register", "unregister")
            else f"{payload.get('repo', '')}#{payload.get('number', '')}"
        ),
        payload=payload,
        request_deadline_s=(
            27.0 if kind == "register" and payload.get("worktrees_command") else 5.0
        ),
        fallback=_fallback,
    )


def _cmd_watch_subscribe(args: argparse.Namespace) -> int:
    from .watch_subscription import subscribe

    return subscribe(args, _watch_request)


def _cmd_watch_unsubscribe(args: argparse.Namespace) -> int:
    from .watch_notification import ACKNOWLEDGED_NOTIFICATIONS

    payload = {"repo": args.repo, "number": args.number, "subscriber_id": args.subscriber_id}
    if getattr(args, "worktrees_command", None):
        payload["worktrees_command"] = args.worktrees_command
    if getattr(args, "registration_id", None) is not None:
        health = _watch_request("health", {})
        if ACKNOWLEDGED_NOTIFICATIONS not in health.get("capabilities", []):
            print(json.dumps({"error": "watch owner lacks generation-fenced cancellation"}))
            return 1
        payload["registration_id"] = args.registration_id
    result = _watch_request(
        "unregister", payload,
    )
    if "registration_id" in payload and result.get("unregistered") and (
        result.get("registration_id") != payload["registration_id"]
        or result.get("notification_protocol") != ACKNOWLEDGED_NOTIFICATIONS
    ):
        result = {"error": "ambiguous cancellation after owner rollover", "ambiguous_cancellation": True}
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(result)
    return 0 if result.get("unregistered") else 1


def _cmd_watch_status(args: argparse.Namespace) -> int:
    result = _watch_request("status", {"repo": "", "number": 0}, boot_wait_s=0.0, boot=False)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        subscribers = result.get("subscribers") or {}
        if not subscribers:
            print("no watch daemon reachable, or no active subscriptions")
        for key, ids in subscribers.items():
            print(f"{key}: {', '.join(ids)}")
        for delivery in result.get("pending_deliveries", []):
            print(f"pending delivery: {json.dumps(delivery, sort_keys=True)}")
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    """Ensure the governed owner or run the legacy foreground daemon.

    For the legacy foreground daemon, a long-lived host is deferred to a
    follow-up per ``docs/patterns/service-lifecycle-supervision.md`` -- this
    first slice is manually invocable and auto-booted on demand by
    ``_watch_boot`` (``call_with_fallback``'s own boot path), matching
    ``agent-worktrees``' resident status-monitor's own bootstrap shape
    before its own supervised-task wiring landed. The single-instance lease
    (not just "last rendezvous-file write wins") is what actually makes two
    racing ``_watch_boot`` callers safe: the loser raises
    ``AlreadyRunningError`` and exits 0 immediately rather than silently
    running a second, orphaned daemon nobody will ever discover.

    On startup the daemon reattaches every subscription a prior generation
    persisted (``WatchDaemon``'s own ``_reattach_from_disk``) -- a
    ``serve stop`` followed by ``serve restart`` (the update path) never
    silently drops a caller that's suspended waiting on this daemon to wake
    it.
    """
    if _WATCH_INVOCATION is not None:
        from .master_cli import serve_governed

        return serve_governed(
            _WATCH_INVOCATION, args,
            fetch=_watch_github_snapshot, native_fetch=_watch_native_snapshot,
        )
    if getattr(args, "passive_instance", None) or getattr(args, "port", 0):
        raise PermissionError("watch passive entry requires an explicit installation context")
    from .watch_daemon import state_dir
    from .watch_transition_active import preflight_watch_state
    from .watch_transition_fresh import has_pending_fresh_bootstrap

    if not has_pending_fresh_bootstrap(state_dir()):
        preflight_watch_state()
    return cast(Callable[[argparse.Namespace], int], _serve_legacy)(args)


@daemon_entrypoint("agent-pull-requests", source=__file__, purpose="production")
def _serve_legacy(args: argparse.Namespace) -> int:
    """Admit only the actual standalone foreground owner, not its controller."""
    from single_instance_lease import AlreadyRunningError, SingleInstance
    from work_coalescing_singleton import CoalescingServer

    from .master_cli import wrap_daemon_fetch
    from .watch_daemon import WatchDaemon, rendezvous_fields, state_dir, write_lock_data
    from .watch_retirement import WatchRetirement
    from .watch_transition_active import preflight_watch_state, serve_active_isolated
    from .watch_transition_fresh import bootstrap_fresh_isolated_root

    root = state_dir()
    fetch = wrap_daemon_fetch(_watch_github_snapshot, state_root=root)
    bootstrap_fresh_isolated_root(root)
    mode = preflight_watch_state(root)
    if mode == "active":
        return serve_active_isolated(
            root, fetch=fetch, native_fetch=_watch_native_snapshot,
            poll_interval=args.poll_interval, drain_timeout=_WATCH_HANDLER_DRAIN_TIMEOUT_S,
        )
    lease = SingleInstance(root, service="agent-pull-requests-watch")
    try:
        lease.acquire()
    except AlreadyRunningError as exc:
        print(f"agent-pull-requests: watch daemon already running (pid {exc.holder_pid})")
        return 0

    with WatchRetirement(timeout=_WATCH_HANDLER_DRAIN_TIMEOUT_S) as retirement:
        retirement.release = lease.release
        daemon = WatchDaemon(
            fetch=fetch, native_fetch=_watch_native_snapshot,
            poll_interval=args.poll_interval,
        )
        retirement.close_owner = daemon.close
        server = CoalescingServer(daemon.compute, on_idle=None)
        retirement.server = server
        server.start()
        write_lock_data(rendezvous_fields(server))
        print(f"agent-pull-requests: watch daemon listening ({server.rendezvous()['endpoint']})")
        try:
            daemon.wait_for_shutdown()
        except KeyboardInterrupt:
            pass
    return 0


def _cmd_serve_stop(args: argparse.Namespace) -> int:
    """Request a graceful shutdown of a running daemon over the control
    plane (not a process kill): it finishes its current poll tick, closes
    its listener, and releases its single-instance lease, exiting cleanly.
    Every subscription is already durable (persisted on every mutation), so
    nothing is lost -- 'serve' (or the next auto-boot) reattaches all of
    them."""
    if _WATCH_INVOCATION is not None:
        from .watch_entry import stop

        result = {"shutting_down": stop(_WATCH_INVOCATION)}
    else:
        result = _watch_request("shutdown", {"repo": "", "number": 0}, boot_wait_s=0.0, boot=False)
    ok = bool(result.get("shutting_down"))
    if args.json:
        print(json.dumps({"stopped": ok, **result}, indent=2, sort_keys=True))
    elif ok:
        print("agent-pull-requests: watch daemon is shutting down")
    else:
        print("agent-pull-requests: no watch daemon reachable")
    return 0 if ok else 1


def _cmd_serve_status(args: argparse.Namespace) -> int:
    """Daemon health (pid, subscriber/key counts) -- distinct from
    ``watch status``'s per-subscriber listing."""
    result = _watch_request("health", {"repo": "", "number": 0}, boot_wait_s=0.0, boot=False)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    elif "pid" in result:
        print(
            f"running (pid {result['pid']}) · "
            f"{result.get('subscriber_count', 0)} subscriber(s) across "
            f"{result.get('active_keys', 0)} PR(s)"
        )
    else:
        print("not running")
    return 0 if "pid" in result else 1


def _cmd_serve_restart(args: argparse.Namespace) -> int:
    """Stop (if running) then start a fresh daemon on *this* invocation's
    interpreter -- the update/reattach path: every durable subscription
    survives (see ``_cmd_serve``'s own docstring), so 'restart to pick up
    an update' never orphans a caller that's suspended waiting on a PR."""
    if _WATCH_INVOCATION is not None:
        from .watch_entry import ensure

        was_running = ensure(_WATCH_INVOCATION, restart=True)
        if args.json:
            print(json.dumps({"restarted": True, "was_running": was_running}))
        else:
            print("agent-pull-requests: watch daemon restarted")
        return 0
    from single_instance_lease import AlreadyRunningError, SingleInstance

    from .watch_daemon import state_dir
    from .watch_storage import WATCH_ENGINE_GENERATION, WATCH_MAP_ENGINE_GENERATION
    from .watch_transition_active import active_lease_probe, preflight_watch_state
    from .watch_transition_fresh import bootstrap_fresh_isolated_root

    root = state_dir()
    bootstrap_fresh_isolated_root(root)
    mode = preflight_watch_state(root)
    expected_identity: tuple[int, int] | None = None
    lease: SingleInstance | None
    if mode == "active":
        probe = active_lease_probe(root)
        lease, expected_identity = (None, None) if probe is None else probe
        restart_generation = WATCH_MAP_ENGINE_GENERATION
    else:
        lease = SingleInstance(root, service="agent-pull-requests-watch")
        restart_generation = WATCH_ENGINE_GENERATION

    def _probe_lease(target: SingleInstance) -> None:
        if expected_identity is None:
            target.acquire()
        else:
            target.acquire(expected_file_identity=expected_identity)

    if lease is None:
        was_running = False
    else:
        try:
            _probe_lease(lease)
        except AlreadyRunningError:
            was_running = True
        else:
            lease.release()
            was_running = False
    if was_running and lease is not None:
        stop_result = _watch_request(
            "shutdown", {"repo": "", "number": 0, "restart_engine_generation": restart_generation},
            boot_wait_s=0.0, boot=False,
        )
        if not stop_result.get("shutting_down"):
            print(stop_result.get("error") or "agent-pull-requests: could not reach the running daemon to stop it")
            return 1
        # A persistent rendezvous file is not proof of lease availability.
        deadline = time.monotonic() + _WATCH_RESTART_STOP_TIMEOUT_S
        while time.monotonic() < deadline:
            try:
                _probe_lease(lease)
            except AlreadyRunningError:
                time.sleep(0.2)
            else:
                lease.release()
                break
        else:
            message = "watch daemon did not release its lease; successor not started"
            print(json.dumps({"error": message}) if args.json else f"agent-pull-requests: {message}")
            return 1
    _watch_boot()
    # Confirm a live response, not merely the predecessor's leftover metadata.
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        health = _watch_request("health", {"repo": "", "number": 0}, boot_wait_s=0.0, boot=False)
        if "pid" in health:
            if args.json:
                print(json.dumps({"restarted": True, "was_running": was_running}))
            else:
                print("agent-pull-requests: watch daemon restarted")
            return 0
        time.sleep(0.2)
    print("agent-pull-requests: restart requested, but the new daemon has not answered yet")
    return 1


def build_parser() -> argparse.ArgumentParser:
    from .native_cli import MergeMethodAction, validate_selector

    parser = argparse.ArgumentParser(
        prog="agent-pull-requests",
        description="Cross-repository pull-request commands for owner/repo targets.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)
    from . import attention_cli, attribution_cli, master_cli, report_cli, workspace_cli
    cast(Callable[[Any], None], workspace_cli.add_parser)(subparsers)
    cast(Callable[[Any], None], report_cli.add_parser)(subparsers)
    attention_cli.add_parser(subparsers)
    master_cli.add_parser(subparsers)
    attribution_cli.add_parser(subparsers, prefix_factory=lambda: _agent_worktrees_prefix() if _WATCH_INVOCATION is not None else None)

    status = subparsers.add_parser("status", help="read one pull request by owner/repo + number")
    status.add_argument(
        "--repo",
        required=True,
        type=_validate_repo_slug,
        help="owner/name (or configured project/repository with --worktrees-command)",
    )
    status.add_argument("--number", required=True, type=int, help="pull request number")
    status.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    status.set_defaults(handler=_cmd_status)

    create = subparsers.add_parser("create", help="open a pull request on owner/repo")
    create.add_argument("--repo", required=True, type=_validate_repo_slug, help="owner/name")
    create.add_argument("--head", required=True, help="head branch (must already be pushed)")
    create.add_argument("--base", default=None, help="base branch (defaults to the repo default)")
    create.add_argument("--title", required=True, help="pull request title")
    create_body = create.add_mutually_exclusive_group()
    create_body.add_argument("--body", default="", help="pull request body (default: empty)")
    create_body.add_argument("--body-file", help="UTF-8 body file read by the native owner")
    create.add_argument("--draft", action="store_true", help="open as a draft pull request")
    create.add_argument(
        "--claimant-dir",
        default=None,
        help="absolute path to the tracked claimant worktree when running from an arbitrary directory",
    )
    create.add_argument("--source-workspace", help="Exact reachable delegated Git root (native only)")
    create.add_argument("--expected-head", help="Full reviewed source commit (native only)")
    create.add_argument("--config", help="Explicit delivered worker policy (native only)")
    create.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    create.set_defaults(handler=_cmd_create)

    merge = subparsers.add_parser("merge", help="merge an existing pull request")
    merge.add_argument("--repo", required=True, type=_validate_repo_slug, help="owner/name")
    merge.add_argument("--number", required=True, type=int, help="pull request number")
    method_group = merge.add_mutually_exclusive_group()
    method_group.add_argument(
        "--squash", dest="method", action=MergeMethodAction, nargs=0, const="squash",
        help="squash-merge (default)",
    )
    method_group.add_argument(
        "--merge", dest="method", action=MergeMethodAction, nargs=0, const="merge", help="ordinary merge commit"
    )
    method_group.add_argument(
        "--rebase", dest="method", action=MergeMethodAction, nargs=0, const="rebase", help="rebase-merge"
    )
    merge.set_defaults(method="squash", method_explicit=False)
    merge.add_argument(
        "--auto", action="store_true", help="enable auto-merge instead of merging immediately"
    )
    merge.add_argument(
        "--delete-branch", action="store_true", help="delete the head branch after merging"
    )
    merge.add_argument(
        "--consent", action="store_true",
        help="signal merge consent or auto-complete instead of direct --now merge (native --worktrees-command only)",
    )
    merge.add_argument(
        "--dry-run", action="store_true",
        help="preview native merge or consent eligibility without mutating the PR (native --worktrees-command only)",
    )
    merge.add_argument(
        "--claimant-dir",
        default=None,
        help="absolute path to the tracked claimant worktree when running native merge from an arbitrary directory",
    )
    merge.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    merge.set_defaults(handler=_cmd_merge)

    wait = subparsers.add_parser("wait", help="poll a pull request until it merges or closes")
    wait.add_argument("--repo", required=True, type=_validate_repo_slug, help="owner/name")
    wait.add_argument("--number", required=True, type=int, help="pull request number")
    wait.add_argument("--interval", type=float, default=15.0, help="poll interval in seconds")
    wait.add_argument("--timeout", type=float, default=600.0, help="give up after this many seconds")
    wait.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    wait.set_defaults(handler=_cmd_wait)

    for command in (status, create, merge, wait):
        command.add_argument(
            "--worktrees-command", type=validate_selector,
            help="absolute attributable Worktrees command for native configured PR operations",
        )
    for command in (status, wait):
        command.add_argument("--master-config", default=None, help="master federation JSON path")

    from .native_author import add_parsers as add_author_parsers
    add_author_parsers(subparsers, repo_type=_validate_repo_slug, handler=_cmd_native)
    from .native_creation_cancel import add_parser as add_cancellation_parser
    cast(Callable[..., None], add_cancellation_parser)(subparsers, _cmd_native)
    from .native_threads import add_parser as add_threads_parser
    cast(Callable[..., None], add_threads_parser)(
        subparsers, repo_type=_validate_repo_slug, handler=_cmd_native,
    )
    from .native_diff import add_parser as add_diff_parser
    cast(Callable[..., None], add_diff_parser)(
        subparsers, repo_type=_validate_repo_slug, handler=_cmd_native,
    )
    from .native_associations import add_parser as add_associations_parser
    add_associations_parser(subparsers, handler=_cmd_native)

    watch = subparsers.add_parser(
        "watch", help="non-blocking subscription against the shared watch daemon"
    )
    watch_sub = watch.add_subparsers(dest="watch_command", required=True)

    from .watch_subscription import add_subscribe_parser

    add_subscribe_parser(watch_sub, repo_type=_validate_repo_slug, handler=_cmd_watch_subscribe)

    watch_unsubscribe = watch_sub.add_parser(
        "unsubscribe", help="cancel a registration or its pending delivery"
    )
    watch_unsubscribe.add_argument("--repo", required=True, type=_validate_repo_slug)
    watch_unsubscribe.add_argument("--number", required=True, type=int)
    watch_unsubscribe.add_argument("--subscriber-id", required=True)
    watch_unsubscribe.add_argument("--registration-id", help="cancel only this exact registration")
    watch_unsubscribe.add_argument("--worktrees-command")
    watch_unsubscribe.add_argument("--json", action="store_true")
    watch_unsubscribe.set_defaults(handler=_cmd_watch_unsubscribe)

    watch_status = watch_sub.add_parser(
        "status", help="list active subscriptions, if a daemon answers"
    )
    watch_status.add_argument("--json", action="store_true")
    watch_status.set_defaults(handler=_cmd_watch_status)

    watch_health = watch_sub.add_parser(
        "health", help="daemon health (pid, subscriber/key counts) -- never auto-boots"
    )
    watch_health.add_argument("--json", action="store_true")
    watch_health.set_defaults(handler=_cmd_serve_status)

    serve = subparsers.add_parser(
        "serve", help="run the resident PR-watch daemon in the foreground"
    )
    serve.add_argument("--poll-interval", type=float, default=30.0, help="seconds between polls per watched PR")
    serve.add_argument("--passive-instance", help=argparse.SUPPRESS)
    serve.add_argument("--port", type=int, default=0, help=argparse.SUPPRESS)
    serve.set_defaults(handler=_cmd_serve)

    stop = subparsers.add_parser(
        "stop", help="gracefully stop a running watch daemon -- never auto-boots"
    )
    stop.add_argument("--json", action="store_true")
    stop.set_defaults(handler=_cmd_serve_stop)

    restart = subparsers.add_parser(
        "restart",
        help="stop (if running) then start a fresh watch daemon -- the update/reattach path",
    )
    restart.add_argument("--json", action="store_true")
    restart.set_defaults(handler=_cmd_serve_restart)

    version = subparsers.add_parser("version", help="print the agent-pull-requests version and exit")
    version.set_defaults(handler=_cmd_version)

    return parser


def main(
    argv: list[str] | None = None, *, workspace_host: Any = None,
    attention_host: Any = None, report_host: Any = None,
) -> int:
    global _WATCH_INVOCATION
    # Older Manager footprints invoke this callback even for the on-demand CLI.
    if (sys.argv[1:] if argv is None else argv) == ["__source-start"]:
        return 0
    args = build_parser().parse_args(argv)
    if args.command == "workspace":
        from .workspace_cli import run as run_workspace
        return cast(Callable[..., int], run_workspace)(args, workspace_host)
    if args.command == "attention":
        from .attention_cli import run as run_attention
        return cast(Callable[..., int], run_attention)(args, attention_host)
    if args.command == "report":
        from .report_cli import run as run_report
        return cast(Callable[..., int], run_report)(args, report_host)
    if args.command == "master":
        from .master_cli import installation_state_root, run_master_command
        from .watch_invocation import WatchInvocation
        inv = WatchInvocation.capture(require_selected=False)
        return run_master_command(args, state_root=installation_state_root(inv))
    from .watch_invocation import WatchInvocation
    previous = _WATCH_INVOCATION
    _WATCH_INVOCATION = WatchInvocation.capture(
        require_selected=not (args.command == "serve" and args.passive_instance),
    )
    try:
        return cast(Callable[[argparse.Namespace], int], args.handler)(args)
    finally:
        _WATCH_INVOCATION = previous


if __name__ == "__main__":
    from ._process_entry import run as _process_entry
    raise SystemExit(_process_entry(main))
