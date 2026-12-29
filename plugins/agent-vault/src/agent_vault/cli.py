"""Command-line interface for agent-vault."""

from __future__ import annotations

import contextlib
from functools import partial
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, cast

from agent_procutil import no_window_kwargs

from . import config, launch, rendezvous
from .cache_manifests import read_cache_manifest
from .cache_machine_cli import cmd_cache_verify as cmd_cache_verify, register_prepare, register_verify
from .cache_observation_client import command as cmd_cache_inspect, register as register_inspect  # noqa: F401
from .cache_targets import command_entries as command_entries, command_plan, status_command as cmd_cache_status
from .cli_diagnostics import register as register_diagnostics
from .gateway_token_client import register as register_gateway_token
from .token_cache_cli import register as register_token_cache
from .cli_status import (
    _TRANSPORT_LABELS as _TRANSPORT_LABELS,
    _vault_status_label as _vault_status_label,
)
from .config import IS_WINDOWS as IS_WINDOWS
from .config import SOCKET_PATH, ResolvedVault
from .command_transport import CommandRoute, has_read_sender, startup_ping
from .credential_reads import cmd_get as cmd_get, legacy_cache_entry
from .mutation_client import _ensure_unlocked_service as _ensure_unlocked_service, ordinary_mutation
from .password_lifetime import register as register_password_policy
from .prompt import prompt_password as gui_prompt_password
from .terminal_input import (
    _has_controlling_tty as _has_controlling_tty,
    _read_password_from_tty as _read_password_from_tty,
)
from .transport_binding import MutationBinding
from .vault_registry_cli import cmd_vault_add as cmd_vault_add, register as register_vault_registry
from .winpipe import pipe_send

_read_cache_manifest = read_cache_manifest


def _detect_wsl() -> bool:
    """Detect WSL via env var or /proc/version."""
    if IS_WINDOWS:
        return False
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        return "microsoft" in Path("/proc/version").read_text().lower()
    except OSError:
        return False


IS_WSL = _detect_wsl()
PASSWORD_MUTATION_TIMEOUT = 30.0


def _in_ssh_session() -> bool:
    """Whether this process is running inside an inbound SSH session.

    A client GUI dialog can only reach the operator at an interactive desktop; over
    a non-interactive SSH session there is no desktop they are watching, so a
    GUI-based unlock prompt would block (or time out) on a dialog no one can answer.
    """
    return bool(os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"))

# Timeout (seconds) for the silent provider-only unlock probe -- long enough for
# the daemon to run its unlock providers (e.g. a ~3 s broker fetch + a KeePassXC
# verify), short enough that a miss falls back to the interactive prompt promptly.
PROVIDER_UNLOCK_TIMEOUT = 10.0


# ---------------------------------------------------------------------------
# IPC client
# ---------------------------------------------------------------------------


def _send_socket(
    request: dict[str, Any], timeout: float | None = 5.0, path: str = SOCKET_PATH
) -> dict[str, Any] | None:
    """Try sending a command via Unix socket (``path`` defaults to ``SOCKET_PATH``)."""
    if sys.platform == "win32":
        return None
    import socket as _sock

    connect_timeout = 5.0
    try:
        s = _sock.socket(_sock.AF_UNIX, _sock.SOCK_STREAM)
        s.settimeout(connect_timeout)
        s.connect(path)
        s.settimeout(timeout)
        s.sendall((json.dumps(request) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        s.close()
        response = json.loads(buf.decode().strip())
        return response if isinstance(response, dict) else None
    except Exception:
        return None


def _send_tcp(request: dict[str, Any], host: str, port: int, timeout: float | None) -> dict[str, Any] | None:
    """Try sending a command via TCP to a specific host:port."""
    import socket

    connect_timeout = 5.0
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(connect_timeout)
        s.connect((host, port))
        s.settimeout(timeout)
        s.sendall((json.dumps(request) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        s.close()
        response = json.loads(buf.decode().strip())
        return response if isinstance(response, dict) else None
    except Exception:
        return None


def _windows_run_dirs() -> list[Path]:
    """Candidate Windows-side agent-vault runtime dirs, seen from WSL via ``/mnt/c``.

    A WSL guest has no local daemon; it reaches the Windows-hosted vault. The
    Windows daemon advertises its endpoint under ``%USERPROFILE%\\.agent-vault\\run``,
    visible from WSL at ``/mnt/c/Users/<user>/.agent-vault/run``. Honors an
    explicit ``AGENT_VAULT_WINDOWS_RUN_DIR`` override; otherwise globs the mounted
    Windows profiles (skipping system profiles), newest ``endpoint.json`` first.
    """
    override = os.environ.get("AGENT_VAULT_WINDOWS_RUN_DIR")
    if override:
        return [Path(override)]
    mount = os.environ.get("AGENT_VAULT_WINDOWS_MOUNT", "/mnt/c")
    users = Path(mount) / "Users"
    skip = {"public", "default", "default user", "all users"}
    candidates: list[tuple[float, Path]] = []
    try:
        for profile in users.iterdir():
            if profile.name.lower() in skip:
                continue
            ep = profile / ".agent-vault" / "run" / "endpoint.json"  # marketplace-isolation: allow legacy compatibility root
            try:
                mtime = ep.stat().st_mtime
            except OSError:
                continue
            candidates.append((mtime, ep.parent))
    except OSError:
        return []
    candidates.sort(reverse=True)  # newest advertised endpoint wins
    return [d for _, d in candidates]


def _read_windows_endpoint(
    *,
    strict: bool = False,
) -> "rendezvous.Endpoint | None":
    """Read the Windows-side rendezvous file from WSL; ``None`` if none found.

    The recorded ``pid`` is a *Windows* pid, meaningless to a Linux
    ``pid_alive`` check, so staleness here is left to the actual send. Only
    non-strict callers retain legacy-dial fallback. The endpoint is re-tagged
    ``source="windows"`` so the caller keeps the resolved cross-boundary host.
    """
    from dataclasses import replace

    for run in _windows_run_dirs():
        ep = (
            rendezvous.read_endpoint_strict(run)
            if strict
            else rendezvous.read_endpoint(run)
        )
        if ep is not None:
            return replace(ep, source="windows")
    return None


def _discover_endpoint(
    context: ResolvedVault,
    *,
    strict: bool = False, native_local_only: bool = False,
) -> "rendezvous.Endpoint | None":
    """Discover the daemon endpoint via the rendezvous ladder, or ``None``.

    Ladder: explicit ``AGENT_VAULT_ENDPOINT`` override -> the local rendezvous
    file (a daemon on this host) -> (WSL only) the Windows-side rendezvous file.
    Returns ``None`` when nothing is discovered so the caller falls back to
    exactly today's legacy dial (UDS->TCP / fixed port).
    """
    override = os.environ.get(config.ENDPOINT_ENV)
    if override == "" and config.PINNED_CONTEXT_ENV in os.environ:
        override = None
    expected_installation = config.installation_id()
    if native_local_only:
        return rendezvous.discover_local_native(config.run_dir(), override, expected_installation, is_windows=IS_WINDOWS)
    endpoint: rendezvous.Endpoint | None
    if strict:
        if override is not None:
            endpoint = rendezvous.Endpoint.parse(override, source="env")
            rendezvous.validate_endpoint(endpoint)
            return endpoint
        endpoint = rendezvous.read_endpoint_strict(config.run_dir())
        if (
            endpoint is not None
            and expected_installation
            and endpoint.installation_id not in (None, expected_installation)
        ):
            raise rendezvous.EndpointUnavailable("Selected vault endpoint has another installation")
        if endpoint is not None:
            if rendezvous.is_stale(endpoint, probe=rendezvous.connect_probe):
                raise rendezvous.EndpointUnavailable("Selected vault endpoint is unavailable")
            return endpoint
    else:
        try:
            endpoint = rendezvous.resolve(
                config.run_dir(),
                override=override,
                probe=rendezvous.connect_probe,
            )
            if (
                expected_installation
                and endpoint.installation_id not in (None, expected_installation)
            ):
                return None
            return endpoint
        except rendezvous.EndpointUnavailable:
            pass
    if IS_WSL:
        endpoint = _read_windows_endpoint(strict=strict)
        if (
            endpoint is not None
            and expected_installation
            and endpoint.installation_id not in (None, expected_installation)
        ):
            if strict:
                raise rendezvous.EndpointUnavailable("Selected vault endpoint has another installation")
            return None
        return endpoint
    return None


def send_command(
    request: dict[str, Any],
    timeout: float | None = 5.0,
    *,
    strict_endpoint: bool = False,
    require_endpoint: bool = False,
    binding: MutationBinding | None = None,
    _context: ResolvedVault | None = None,
    _route: CommandRoute | None = None,
) -> dict[str, Any] | None:
    """Send a JSON command to the vault service."""
    from .command_transport import TransportBoundary, send_command as send
    from .extensions import TransportContext, get_registry

    boundary = TransportBoundary(
        resolve_context=config.resolve_context,
        discover=_discover_endpoint,
        socket_send=_send_socket,
        tcp_send=_send_tcp,
        pipe_send=pipe_send,
        registry=get_registry,
        transport_context=TransportContext,
        is_windows=IS_WINDOWS,
        is_wsl=IS_WSL,
        host=os.environ.get("AGENT_VAULT_HOST", "127.0.0.1"),
        unavailable=rendezvous.EndpointUnavailable,
        invalid=rendezvous.EndpointStateError,
    )
    return send(
        boundary, request, timeout, strict_endpoint=strict_endpoint,
        require_endpoint=require_endpoint, binding=binding, _context=_context, _route=_route,
    )


# ---------------------------------------------------------------------------
# Service lifecycle
# ---------------------------------------------------------------------------


def _startup_ping() -> dict[str, Any] | None:
    """Do not accept an unrelated legacy TCP listener as this installation."""
    if not (IS_WSL or IS_WINDOWS) or has_read_sender():
        return startup_ping(send_command, rendezvous.EndpointUnavailable)
    route = CommandRoute()
    response = startup_ping(partial(send_command, _route=route), rendezvous.EndpointUnavailable)
    return route.qualify_health(response) if response is not None else None


def _start_service_systemd() -> bool:
    return launch.start_systemd(_startup_ping, _ready_for_work)


def _unverified_windows_owner(response: dict[str, Any]) -> bool:
    if not IS_WINDOWS and response.get("_host_owned_selection") is not True:
        return False
    from .serving_context import unverified_provider
    return unverified_provider(
        response, is_windows=IS_WINDOWS, delegated_core=response.get("_delegated_core") is True,
        host_owned_selection=response.get("_host_owned_selection") is True,
    )


def _ready_for_work(response: dict[str, Any] | None) -> bool:
    return (isinstance(response, dict) and response.get("ok") is True
        and response.get("accepting_work", True) is True
        and not _unverified_windows_owner(response)
    )


def _runtime_active() -> bool:
    from .configuration import runtime_enabled

    if not runtime_enabled():
        print("Agent Vault is inactive; runtime activation requires enabled=true.", file=sys.stderr)
        return False
    return True


def start_service(tcp_port: int | None = None, *, quiet: bool = False) -> bool:
    """Start the vault service in the background."""
    if tcp_port is not None and tcp_port != 0:
        raise ValueError(
            "Static TCP ports are not supported; local agent-vault always uses "
            "a dynamic loopback port (0)"
        )
    if not _runtime_active():
        return False
    context = config.resolve_context()
    if IS_WSL:
        discovered = _discover_endpoint(context)
        if discovered is not None and discovered.source == "windows":
            return _ready_for_work(_startup_ping())
    bound_port = config.daemon_bind_port(context)
    if (
        tcp_port is None and not IS_WINDOWS and context.sources.get("port") == "default"
        and config.BIND_PORT_ENV not in os.environ and _start_service_systemd()
    ):
        return True
    from .serving_context import ServingContextError

    try:
        return launch.start_serialized(bound_port, ping=_startup_ping, ready=_ready_for_work)
    except ServingContextError as error:
        if not quiet:
            print(f"Vault launch refused ({error.code}): {error}", file=sys.stderr)
        return False


def ensure_service(tcp_port: int | None = None, *, quiet: bool = False) -> bool:
    """Ensure the service is running, starting it if needed.

    On WSL, when the daemon we must reach is the cross-boundary **Windows**
    daemon (discovered via the Windows-side rendezvous file, ``source ==
    "windows"``), never spawn a LOCAL daemon. A WSL interop consumer has no
    local KeePass DB; a local daemon would bind the unix socket and write a
    *local* rendezvous file that then **shadows** the Windows daemon (the local
    file resolves ahead of the Windows-side one). Rely on the interop relay and
    fail fast when the host daemon is unreachable, rather than starting a
    shadowing local daemon (#3464).
    """
    if tcp_port is not None and tcp_port != 0:
        raise ValueError(
            "Static TCP ports are not supported; local agent-vault always uses "
            "a dynamic loopback port (0)"
        )
    resp = _startup_ping()
    if resp and resp.get("ok"):
        if _ready_for_work(resp):
            return True
        for _ in range(20):
            time.sleep(0.25)
            if _ready_for_work(_startup_ping()):
                return True
        return False
    if IS_WSL:
        discovered = _discover_endpoint(config.resolve_context())
        if discovered is not None and discovered.source == "windows":
            return False
    return start_service(tcp_port, quiet=True) if quiet else start_service(tcp_port)


# ---------------------------------------------------------------------------
# Password prompting (for unlock)
# ---------------------------------------------------------------------------


def prompt_password() -> str | None:
    """Prompt for master password via GUI or terminal."""
    pw = gui_prompt_password("KeePass master password:")
    if pw:
        return pw
    if os.environ.get("VAULT_NONINTERACTIVE"):
        print(
            "Error: vault is locked and no prompt is available.\n"
            "Run 'agent-vault unlock' in an interactive terminal first.",
            file=sys.stderr,
        )
        return None
    return None


def _server_prompted_unlock() -> bool:
    """Ask the vault service to prompt for the password on its own GUI."""
    resp = send_command({"action": "unlock", "prompt": True}, timeout=None)
    if resp is not None:
        if resp.get("ok"):
            return True
        print(f"Unlock failed: {resp.get('error', 'unknown')}", file=sys.stderr)
        return False
    print("Error: vault service not reachable", file=sys.stderr)
    return False


def _provider_only_unlock() -> bool:
    """Ask the daemon to unlock via its unlock-source providers, without prompting.

    Sends a passwordless unlock with prompting left off: the daemon runs its
    registered unlock providers (e.g. the operator-held Vault Broker deposit) and
    unlocks silently if one resolves, otherwise returns ``needs_unlock``. Returns
    ``False`` on any miss so the caller falls back to an interactive prompt --
    never prompts, never blocks on a dialog. This makes a bare ``unlock``
    broker-first (matching the get/has path) on every machine.
    """
    resp = send_command({"action": "unlock"}, timeout=PROVIDER_UNLOCK_TIMEOUT)
    return bool(resp and resp.get("ok"))


def _terminal_unlock_local() -> bool:
    """Read the master password on this terminal and unlock the local service."""
    pw = _read_password_from_tty("KeePass master password: ")
    if pw is None:
        print(
            "Error: terminal unlock needs an interactive controlling terminal, "
            "but none is available.",
            file=sys.stderr,
        )
        return False
    if not pw:
        return False
    resp = send_command({"action": "unlock", "password": pw}, timeout=None)
    if resp is not None:
        if resp.get("ok"):
            return True
        print(f"Unlock failed: {resp.get('error', 'unknown')}", file=sys.stderr)
        return False
    print("Error: vault service not reachable", file=sys.stderr)
    return False


def auto_unlock() -> bool:
    """Acquire the master password and unlock the CLI backend.

    Prefers the richest prompt available and always falls back to an inline
    terminal prompt when a controlling terminal is present -- so a bare ``unlock``
    reaches the operator even on a headless/SSH host where no GUI dialog can be
    displayed. (Unlock-source providers -- e.g. an operator-held value -- are
    consulted daemon-side before any prompt.) When there is no GUI *and* no
    controlling terminal, it returns ``False`` rather than stalling.

    The controlling-terminal prompt is preferred over the service-side GUI: the
    latter is a blocking dialog (a ``powershell.exe`` WinForms prompt on WSL, a
    ``zenity``/``kdialog`` dialog on Linux) that *hangs* -- and holds the daemon's
    prompt lock -- when it cannot be displayed (headless / SSH / remote desktop).
    If the operator typed ``unlock`` at a terminal, that terminal is where to
    reach them, so we prompt inline there directly and never risk that stall.
    """
    if os.environ.get("VAULT_UNLOCK_TERMINAL"):
        return _terminal_unlock_local()
    # Broker-first: let the daemon resolve via its unlock-source providers (e.g.
    # the operator-held Vault Broker deposit) with no prompt. When the master
    # password is held, a bare `unlock` succeeds silently here -- on every machine
    # -- matching the get/has path, before any interactive prompt is considered.
    if _provider_only_unlock():
        return True
    # Reach the operator where they are: a controlling terminal wins over the
    # (blocking) service-side GUI. This inline unlock sends the password directly,
    # so it never touches the daemon's prompt path or its prompt lock.
    if _has_controlling_tty():
        return _terminal_unlock_local()
    if IS_WSL:
        # No controlling terminal, but a Windows-side GUI may still reach the
        # operator; let the service resolve providers and prompt there.
        print("[agent-vault] Requesting password via vault service...", file=sys.stderr)
        return _server_prompted_unlock()
    # A client GUI dialog only reaches the operator at an interactive desktop. Over
    # a non-interactive SSH session there is no desktop they are watching, so
    # popping it would block (up to the prompt timeout) on a dialog no one can
    # answer -- notably a Windows host reached over SSH with a live console session
    # (#3501). Fail fast to the actionable needs_unlock instead, matching the
    # headless behavior, rather than stalling on an unseen dialog.
    if _in_ssh_session():
        return False
    pw = prompt_password()
    if pw:
        resp = send_command({"action": "unlock", "password": pw}, timeout=15.0)
        if resp and resp.get("ok"):
            return True
        if resp:
            print(f"Unlock failed: {resp.get('error', 'unknown')}", file=sys.stderr)
    return False


def prompt_password_with_confirm(title: str = "New Password") -> str | None:
    """Prompt for a new password with confirmation via GUI or terminal."""
    try:
        ps_script = r'''
Add-Type -AssemblyName System.Windows.Forms
$form = New-Object System.Windows.Forms.Form
$form.Text = "TITLE_PLACEHOLDER"
$form.StartPosition = "CenterScreen"
$form.FormBorderStyle = "FixedDialog"
$form.MaximizeBox = $false
$form.TopMost = $true

$lbl1 = New-Object System.Windows.Forms.Label
$lbl1.Text = "Password:"
$lbl1.Location = New-Object System.Drawing.Point(15, 20)
$lbl1.AutoSize = $true
$form.Controls.Add($lbl1)

$box1 = New-Object System.Windows.Forms.TextBox
$box1.Location = New-Object System.Drawing.Point(15, 45)
$box1.Size = New-Object System.Drawing.Size(320, 20)
$box1.UseSystemPasswordChar = $true
$form.Controls.Add($box1)

$lbl2 = New-Object System.Windows.Forms.Label
$lbl2.Text = "Confirm password:"
$lbl2.Location = New-Object System.Drawing.Point(15, 80)
$lbl2.AutoSize = $true
$form.Controls.Add($lbl2)

$box2 = New-Object System.Windows.Forms.TextBox
$box2.Location = New-Object System.Drawing.Point(15, 105)
$box2.Size = New-Object System.Drawing.Size(320, 20)
$box2.UseSystemPasswordChar = $true
$form.Controls.Add($box2)

$ok = New-Object System.Windows.Forms.Button
$ok.Text = "OK"
$ok.Location = New-Object System.Drawing.Point(255, 140)
$ok.DialogResult = [System.Windows.Forms.DialogResult]::OK
$form.AcceptButton = $ok
$form.Controls.Add($ok)

$form.Size = New-Object System.Drawing.Size(370, 210)
if ($form.ShowDialog() -ne "OK" -or -not $box1.Text) { Write-Output "CANCELLED"; return }
if ($box1.Text -ne $box2.Text) { Write-Output "MISMATCH"; return }
Write-Output $box1.Text
'''.replace("TITLE_PLACEHOLDER", title.replace('"', "'"))
        r = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps_script],
            capture_output=True, text=True, timeout=120,
            **no_window_kwargs(),
        )
        pw: str = r.stdout.strip().replace("\r", "")
        if pw == "CANCELLED" or not pw:
            return None
        if pw == "MISMATCH":
            print("Error: passwords do not match", file=sys.stderr)
            return None
        return pw
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass

    if os.environ.get("VAULT_NONINTERACTIVE"):
        return None
    import getpass

    pw1 = getpass.getpass("Password: ")
    if not pw1:
        return None
    pw2 = getpass.getpass("Confirm password: ")
    if pw1 != pw2:
        print("Error: passwords do not match", file=sys.stderr)
        return None
    return pw1


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_has(args: Any) -> int:
    from .read_client import command_has

    return command_has(args)


def cmd_search(args: Any) -> int:
    from .read_client import command_query

    return command_query(args, "search")


def cmd_ping(args: Any) -> int:
    from .service_status import format_service_status, service_status_payload
    from .cache_warm_client import scoped_status

    as_json = bool(getattr(args, "json", False))
    try:
        resp = scoped_status()
    except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError):
        msg = "selected vault context or status could not be qualified"
        if as_json:
            print(json.dumps({"ok": False, "running": False, "error": msg}, sort_keys=True))
        else:
            print(f"Error: {msg}", file=sys.stderr)
        return 1
    if resp and resp.get("ok"):
        status = _vault_status_label(resp["cli"])
        transport_name = resp.get("_transport", "unknown")
        if not isinstance(transport_name, str):
            transport_name = "unknown"
        transport = _TRANSPORT_LABELS.get(transport_name, transport_name)
        if as_json:
            payload = service_status_payload(resp, status=status, transport=transport)
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(format_service_status(resp, status=status, transport=transport))
        return 0
    if as_json:
        print(json.dumps({"ok": False, "running": False, "status": "not_running"}, sort_keys=True))
    else:
        print("Vault service not running")
    return 1


def cmd_installer_readiness(args: Any) -> int:
    """Report config and service readiness without starting or unlocking."""
    from .installer_readiness import emit, evaluate
    from .configuration import runtime_enabled

    try:
        if not runtime_enabled():
            return emit({
                "schema": "copilot-extensions.module-readiness",
                "version": 1, "module": "agent-vault/runtime",
                "state": "configuration-empty",
                "detail": 'Agent Vault is inactive; opt in with "enabled": true in its owning configuration.',
            })
        context = config.resolve_context(strict=True)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        return emit(evaluate(None, None, [str(exc)]))
    route = CommandRoute()
    try:
        service = send_command(
            {"action": "ping"}, strict_endpoint=True, _route=route if IS_WINDOWS or IS_WSL else None,
        )
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        return emit(evaluate(context, None, service_errors=[str(exc)]))
    return emit(evaluate(context, service, route=route))


def cmd_start(args: Any) -> int:
    if not _runtime_active():
        return 2
    resp = _startup_ping()
    if _ready_for_work(resp):
        assert resp is not None
        status = _vault_status_label(resp["cli"])
        print(f"Already running - PID {resp['pid']}, status={status}")
        return 0
    if resp and resp.get("ok") and _unverified_windows_owner(resp):
        print(
            "Error: the delegated Vault core has not verified its serving context."
            if resp.get("_delegated_core") is True else
            "Error: the existing Windows Vault has not verified its serving context; "
            "use the managed interactive AgentVault cutover",
            file=sys.stderr,
        )
        return 1

    if ensure_service():
        resp = _startup_ping()
        if _ready_for_work(resp):
            assert resp is not None
            status = _vault_status_label(resp["cli"])
            print(f"Vault service started - PID {resp['pid']}, status={status}")
            return 0
    print("Error: failed to start vault service", file=sys.stderr)
    return 1


def cmd_source_start(args: Any) -> int:
    from .source_start import command

    return command(args)


def cmd_boot_enrollment(args: Any) -> int:
    from . import boot_enrollment

    startup = args.command == "__serve-boot"
    try:
        if startup:
            boot_enrollment.serve(source=args.source, native_default=args.native_default_owner)
            return 1
        print(boot_enrollment.enroll(dry_run=args.dry_run, expect_sha256=args.expect_sha256), end="")
    except (OSError, ValueError, RuntimeError) as error:
        action = "startup" if startup else "enrollment"
        print(f"Vault boot {action} refused: {error}", file=sys.stderr)
        return 1
    return 0


def cmd_stop(args: Any) -> int:
    resp = send_command({"action": "stop"})
    if resp and resp.get("ok"):
        print("Vault service stopped")
        return 0
    print("Vault service not running")
    return 1


def cmd_lock(args: Any) -> int:
    resp = send_command({"action": "lock"})
    if resp and resp.get("ok"):
        if resp.get("was_unlocked"):
            print("Vault locked")
        else:
            print("Vault already locked")
        return 0
    print("Vault service not running")
    return 1


def _current_vault_unlocked(resp: dict[str, Any] | None, context: ResolvedVault | None = None) -> bool:
    """Return whether the service has the current vault unlocked."""
    if not resp or not resp.get("ok"):
        return False
    context = context or config.resolve_context()
    if context.kpdb:
        return context.kpdb in resp.get("unlocked_vaults", [])
    return resp.get("cli") == "unlocked"


def cmd_unlock(args: Any) -> int:
    from .unlock_client import command

    return command(args)


@ordinary_mutation
def cmd_add(args: Any) -> int:
    from .keepassxc import password_write_error

    if not args.generate and (error := password_write_error(args.password)):
        print(f"Error: {error}", file=sys.stderr)
        return 1
    if not _ensure_unlocked_service():
        return 1

    request = {
        "action": "add",
        "entry": args.entry,
    }
    if args.username:
        request["username"] = args.username
    if args.url:
        request["url"] = args.url
    if args.generate:
        request["generate"] = True
    elif args.password:
        request["password"] = args.password
    else:
        pw = prompt_password_with_confirm("New Entry: " + args.entry)
        if pw is None:
            print("Error: no password provided", file=sys.stderr)
            return 1
        if error := password_write_error(pw):
            print(f"Error: {error}", file=sys.stderr)
            return 1
        request["password"] = pw

    resp = send_command(request, timeout=10.0)
    if resp and resp.get("ok"):
        print(resp.get("message", "Entry created"))
        return 0
    error = resp.get("error", "unknown") if resp else "service unreachable"
    print(f"Error: {error}", file=sys.stderr)
    return 1


def cmd_set_password(args: Any) -> int:
    from .password_command import command

    return command(args)


@ordinary_mutation
def cmd_set_username(args: Any) -> int:
    if not _ensure_unlocked_service():
        return 1

    resp = send_command({
        "action": "set-username",
        "entry": args.entry,
        "username": args.username,
    }, timeout=10.0)
    if resp and resp.get("ok"):
        print(resp.get("message", "Username updated"))
        return 0
    error = resp.get("error", "unknown") if resp else "service unreachable"
    print(f"Error: {error}", file=sys.stderr)
    return 1


def cmd_list(args: Any) -> int:
    from .read_client import command_query

    return command_query(args, "list")


def cmd_show(args: Any) -> int:
    from .read_client import command_query

    return command_query(args, "show")


@ordinary_mutation
def cmd_remove(args: Any) -> int:
    if not _ensure_unlocked_service():
        return 1

    request = {"action": "remove", "entry": args.entry}
    if args.force:
        request["force"] = True
    resp = send_command(request, timeout=10.0)
    if resp and resp.get("ok"):
        print(resp.get("message", "Entry removed"))
        return 0
    error = resp.get("error", "unknown") if resp else "service unreachable"
    print(f"Error: {error}", file=sys.stderr)
    return 1


@ordinary_mutation
def cmd_move(args: Any) -> int:
    if not _ensure_unlocked_service():
        return 1

    request = {"action": "move", "entry": args.entry, "dest": args.dest}
    if args.force:
        request["force"] = True
    resp = send_command(request, timeout=10.0)
    if resp and resp.get("ok"):
        print(resp.get("message", "Entry moved"))
        return 0
    error = resp.get("error", "unknown") if resp else "service unreachable"
    print(f"Error: {error}", file=sys.stderr)
    return 1


def cmd_git_credential(args: Any) -> int:
    from .git_credential_cli import command

    return command(args.op)


def cmd_import_key(args: Any) -> int:
    if getattr(args, "create_only", False):
        from .attachment_import_cli import command

        return command(args)
    if getattr(args, "require_running", False):
        print("Error: --require-running requires --create-only for import-key", file=sys.stderr)
        return 1

    from .legacy_attachment_cli import command_import

    return command_import(args)


def cmd_export_key(args: Any) -> int:
    if getattr(args, "exclusive", False):
        from .attachment_export_cli import command

        return command(args)
    if getattr(args, "require_running", False):
        print("Error: --require-running requires --exclusive for export-key", file=sys.stderr)
        return 1

    from .legacy_attachment_cli import command_export

    return command_export(args)


def _read_seal_input(args: Any) -> bytes | None:
    """Read the plaintext/ciphertext payload from --in FILE or stdin."""
    src = getattr(args, "in_path", None)
    try:
        if src and src != "-":
            return Path(src).read_bytes()
        return sys.stdin.buffer.read()
    except OSError as exc:
        print(f"Error: cannot read input: {exc}", file=sys.stderr)
        return None


def cmd_seal(args: Any) -> int:
    import base64

    if not ensure_service():
        print("Error: service unreachable", file=sys.stderr)
        return 1
    data = _read_seal_input(args)
    if data is None:
        return 1
    resp = send_command({
        "action": "seal",
        "name": args.name,
        "data": base64.b64encode(data).decode(),
    }, timeout=15.0)
    if resp and resp.get("ok"):
        sys.stdout.write(resp["sealed"])
        if sys.stdout.isatty():
            sys.stdout.write("\n")
        return 0
    error = resp.get("error", "unknown") if resp else "service unreachable"
    print(f"Error: {error}", file=sys.stderr)
    return 1


def cmd_unseal(args: Any) -> int:
    import base64
    import binascii

    if not ensure_service():
        print("Error: service unreachable", file=sys.stderr)
        return 1
    blob = _read_seal_input(args)
    if blob is None:
        return 1
    try:
        sealed = blob.decode("utf-8").strip()
    except UnicodeDecodeError:
        print("Error: sealed input is not valid text (expected base64)", file=sys.stderr)
        return 1
    resp = send_command({
        "action": "unseal",
        "name": args.name,
        "sealed": sealed,
    }, timeout=15.0)
    if resp and resp.get("ok"):
        try:
            sys.stdout.buffer.write(base64.b64decode(resp["data"]))
        except (KeyError, binascii.Error, ValueError):
            print("Error: malformed service response", file=sys.stderr)
            return 1
        return 0
    error = resp.get("error", "unknown") if resp else "service unreachable"
    print(f"Error: {error}", file=sys.stderr)
    return 1


def cmd_kek_list(args: Any) -> int:
    if not ensure_service():
        print("Error: service unreachable", file=sys.stderr)
        return 1
    resp = send_command({"action": "kek-list"}, timeout=15.0)
    if not resp or not resp.get("ok"):
        error = resp.get("error", "unknown") if resp else "service unreachable"
        print(f"Error: {error}", file=sys.stderr)
        return 1
    keks = resp.get("keks", [])
    if getattr(args, "json", False):
        print(json.dumps({"keks": keks}))
    else:
        for k in keks:
            print(k)
    return 0


def cmd_cache_populate(args: Any) -> int:
    """Pre-warm the vault cache for a set of entries.

    Entries come from (deduped, in order): explicit ``--entry`` values, a
    ``--manifest`` file, declared targets, and registered cache-source extensions.
    Each entry is fetched so the daemon caches it (and missing entries surface early).
    """
    from .multi_repo import run_scoped_aggregate, should_use_multi_repo_dispatch

    if should_use_multi_repo_dispatch():
        return run_scoped_aggregate(args, cmd_cache_populate, include_entries=True)
    plan = command_plan(args)
    if plan is None:
        return 1
    pairs = plan.entries
    if not pairs:
        print("No entries to cache (no declared targets, --entry, --manifest, or extension).",
              file=sys.stderr)
        return 1

    if plan.service_owned:
        from .cache_maintenance_client import command

        return command(args, pairs, "populate")
    if not ensure_service():
        print("Error: could not start vault service", file=sys.stderr)
        return 1

    verb = "Verifying" if args.verify else "Populating"
    print(f"{verb} cache for {len(pairs)} entr{'y' if len(pairs) == 1 else 'ies'}...")
    from .cache import get_cache
    from .cache_write import format_local_failure

    cache = get_cache()
    if not args.verify:
        try:
            adoption = cache.prepare()
        except (OSError, RuntimeError, ValueError, ImportError):
            print("Error: protected cache adoption failed; originals retained", file=sys.stderr)
            return 1
        if adoption["state"] == "recovering":
            print("Protected cache is recovering; originals retained. Only missing live entries are populated.",
                  file=sys.stderr)
    ok = 0
    failures: list[str] = []
    for entry, field in pairs:
        action = "has" if args.verify else "get"
        request: dict[str, Any] = {"action": action, "entry": entry, "field": field}
        if not args.verify:
            request["refresh"] = True
        if args.prompt and not args.verify:
            request["allow_prompt"] = True
        read_lock = (
            cache.replacement_lock()
            if not args.verify
            else contextlib.nullcontext()
        )
        failure = None
        try:
            with read_lock:
                sender = partial(send_command, strict_endpoint=True) if cache._recovery else send_command
                resp = sender(
                    request, timeout=None if args.prompt else 15.0,
                )
                present = bool(resp and resp.get("ok") and (resp.get("exists", True)))
                if (
                    present
                    and resp is not None
                    and not args.verify
                    and cache.enabled
                    and resp.get("value") is not None
                ):
                    cache_entry = config.normalize_entry(
                        entry,
                        config.resolve_context().group,
                    )
                    legacy = legacy_cache_entry(entry, cache_entry)
                    if legacy is not None and not cache._recovery:
                        cache.migrate_entry(legacy, cache_entry, field)
                    generation = resp.get("generation")
                    update = cache.recover_missing if cache._recovery else cache.reconcile_authoritative
                    if not update(
                        cache_entry,
                        field,
                        resp["value"],
                        generation if cache._recovery or generation is None else int(generation),
                    ):
                        present = False
                        failure = format_local_failure(cache, entry, field)
        except (OSError, RuntimeError, ValueError):
            present, failure = False, f"cache update failed: {entry} [{field}]"
        if present:
            ok += 1
        else:
            failures.append(failure or f"missing: {entry} [{field}]")

    fail = len(pairs) - ok
    if args.verify:
        print(f"Present: {ok}/{len(pairs)}")
    else:
        if cache._recovery:
            print(f"Current credential records: {ok}, {fail} failed; live recovery remains required")
        else:
            print(f"Cached {ok} credential(s), {fail} failed")
    for failure in failures:
        print(f"  {failure}", file=sys.stderr)
    return 1 if fail > 0 else 0


def cmd_cache_clear(args: Any) -> int:
    """Wipe the persistent on-disk credential cache."""
    from .cache import get_cache

    cache = get_cache()
    if cache.clear():
        print("Cache cleared.")
        return 0
    print("Error: could not clear cache", file=sys.stderr)
    return 1


def cmd_which(args: Any) -> int:
    from .multi_repo import run_scoped_which, should_use_multi_repo_dispatch

    if should_use_multi_repo_dispatch():
        return run_scoped_which(args)
    context = config.resolve_context()
    payload = {
        "vault_name": context.vault_name,
        "kpdb": context.kpdb,
        "group": context.group,
        "port": context.port,
        "sources": context.sources,
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0

    print(f"vault: {context.vault_name or '(none)'} ({context.sources.get('vault')})")
    print(f"kpdb: {context.kpdb or '(none)'} ({context.sources.get('kpdb')})")
    print(f"group: {context.group or '(none)'} ({context.sources.get('group')})")
    print(f"port: {context.port} ({context.sources.get('port')})")
    return 0


def cmd_vault_list(args: Any) -> int:
    data = config.load_global_config()
    vaults = config.list_vaults()
    active = config.resolve_context().vault_name
    default = data.get("default_vault")
    if args.json:
        print(json.dumps({"vaults": vaults, "default_vault": default, "active": active}, indent=2))
        return 0
    if not vaults:
        print("No named vaults configured.")
        return 0
    for name in sorted(vaults):
        item = vaults[name]
        markers = []
        if name == default:
            markers.append("default")
        if name == active:
            markers.append("active")
        marker = f" [{' '.join(markers)}]" if markers else ""
        print(f"{name}{marker}")
        print(f"  kpdb: {item.get('kpdb', '(none)')}")
        if item.get("group"):
            print(f"  group: {item['group']}")
        if item.get("port"):
            print(f"  port: {item['port']}")
    return 0


def main(argv: list[str] | None = None) -> int | None:
    from .invocation import invoke_cli
    return invoke_cli(_main, sys.argv[1:] if argv is None else argv)


def _main(argv: list[str] | None = None) -> int | None:
    import argparse

    class _LazyVersionAction(argparse.Action):
        """Defer ``__version__`` resolution until ``--version`` is actually
        passed, instead of eagerly formatting it into every parser build
        (argparse's own ``action="version"`` requires the finished string up
        front, forcing the ``importlib.metadata`` lookup on every invocation
        regardless of subcommand)."""

        def __init__(self, option_strings: list[str], dest: str=argparse.SUPPRESS,
                     default: Any=argparse.SUPPRESS, help: str | None=None) -> None:
            super().__init__(
                option_strings=option_strings, dest=dest, default=default,
                nargs=0, help=help,
            )

        def __call__(self, parser: argparse.ArgumentParser, namespace: argparse.Namespace, values: Any, option_string: str | None=None) -> None:
            import sys as _sys

            from . import __version__
            from .source_build import effective_runtime_version

            parser._print_message(f"agent-vault {effective_runtime_version(__version__)}\n", _sys.stdout)
            parser.exit()

    parser = argparse.ArgumentParser(
        prog="agent-vault",
        description="Local KeePassXC-backed credential CLI",
        epilog="Global context option: --configuration-root DIRECTORY selects repository "
               "configuration without changing the caller directory.",
    )
    parser.add_argument(
        "--version",
        action=_LazyVersionAction,
        help="show program's version number and exit",
    )
    sub = parser.add_subparsers(dest="command")

    from .identity_key import command as identity_key_command

    identity = sub.add_parser("identity-key", help="Provision a shared owner key or pin vault context")
    identity_sub = identity.add_subparsers(dest="identity_command", required=True)
    p = identity_sub.add_parser("context", help="Read configured source metadata without service/cache writes")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=identity_key_command)
    p = identity_sub.add_parser("setup", help="Reuse the live owner key and populate only its protected cache")
    p.add_argument("--entry", default="Identity/PR-attribution")
    p.add_argument("--prompt", action="store_true", help="Explicitly allow unlock prompting")
    p.add_argument("--initialize-owner", action="store_true")
    p.add_argument("--confirm-first-owner", action="store_true")
    p.add_argument("--require-running", action="store_true",
                   help="Require an independently running selected service; never activate it")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=identity_key_command)

    from .ssh_key import command as ssh_key_command

    ssh_key = sub.add_parser("ssh-key", help="Prepare a create-only Vault-backed SSH key")
    ssh_key_sub = ssh_key.add_subparsers(dest="ssh_key_command", required=True)
    p = ssh_key_sub.add_parser("prepare", help="Reuse a validated SSH pair; output public metadata only")
    p.add_argument("--entry", required=True)
    p.add_argument("--initialize", action="store_true")
    p.add_argument("--confirm-initialization", action="store_true")
    p.add_argument("--prompt", action="store_true", help="Explicitly allow unlock prompting")
    p.add_argument("--require-running", action="store_true",
                   help="Require the selected service to be running; never activate it")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=ssh_key_command)

    from .ssh_key_install import command as ssh_key_install_command

    p = ssh_key_sub.add_parser("install", help="Install an existing SSH pair into an owner-private local directory")
    p.add_argument("--entry", required=True)
    p.add_argument("--directory", required=True, help="Absolute dedicated directory; its parent must exist")
    p.add_argument("--expected-fingerprint",
                   help="Require the inspected SHA256 public-key identity before writing local files")
    p.add_argument("--prompt", action="store_true", help="Explicitly allow unlock prompting")
    p.add_argument("--require-running", action="store_true",
                   help="Require the selected service to be running; never activate it")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=ssh_key_install_command)

    from . import authenticated_curl, batch_reads, registry_copy
    batch_reads.add_commands(sub, cmd_get)
    authenticated_curl.add_commands(sub)
    registry_copy.add_commands(sub)

    p = sub.add_parser("has", help="Check if an entry exists")
    p.add_argument("entry", help="Entry path")
    p.set_defaults(func=cmd_has)

    p = sub.add_parser("search", help="Search entries")
    p.add_argument("query", help="Search query")
    p.add_argument("--json", action="store_true", help="Print metadata as JSON")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("ping", help="Check service status")
    p.add_argument("--json", action="store_true", help="Print service status as JSON")
    p.set_defaults(func=cmd_ping)

    p = sub.add_parser(
        "installer-readiness",
        help="Emit the plugin-owned installer/readiness contract state as JSON",
    )
    p.set_defaults(func=cmd_installer_readiness)

    p = sub.add_parser("start", help="Start the vault service")
    p.set_defaults(func=cmd_start)

    p = sub.add_parser("__source-start", help=argparse.SUPPRESS, allow_abbrev=False)
    p.add_argument("--no-service", action="store_true")
    p.set_defaults(func=cmd_source_start)

    p = sub.add_parser("enroll-boot", help="Enroll the selected Linux application without restarting")
    p.add_argument("--dry-run", action="store_true", help="Preview the unit and legacy fingerprint")
    p.add_argument("--expect-sha256", help="Accept this exact historical unit as the replacement base")
    p.set_defaults(func=cmd_boot_enrollment)

    p = sub.add_parser("__serve-boot", help=argparse.SUPPRESS, allow_abbrev=False)
    p.add_argument("--source", required=True, help=argparse.SUPPRESS)
    p.add_argument("--native-default-owner", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_boot_enrollment)

    p = sub.add_parser("stop", help="Stop the vault service")
    p.set_defaults(func=cmd_stop)

    p = sub.add_parser("lock", help="Lock vault and keep service running")
    p.set_defaults(func=cmd_lock)

    p = sub.add_parser("unlock", help="Unlock CLI backend")
    p.add_argument(
        "--terminal", "--here", action="store_true", dest="terminal",
        help="Prompt for the master password on this terminal and unlock the local service.",
    )
    p.set_defaults(func=cmd_unlock)

    p = sub.add_parser("add", help="Create a new vault entry")
    p.add_argument("entry", help="Entry path")
    p.add_argument("-u", "--username", help="Username")
    p.add_argument("--url", help="URL")
    p.add_argument("--password", help="Password (prompted if not given and -g not set)")
    p.add_argument("-g", "--generate", action="store_true", help="Generate a random password")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("set-password", help="Update entry password")
    p.add_argument("entry", help="Entry path")
    p.add_argument("--password", help="New password (prompted if not given)")
    p.set_defaults(func=cmd_set_password)

    p = sub.add_parser("set-username", help="Update entry username")
    p.add_argument("entry", help="Entry path")
    p.add_argument("username", help="New username")
    p.set_defaults(func=cmd_set_username)

    p = sub.add_parser("list", aliases=["ls"], help="List entries under a group")
    p.add_argument("path", nargs="?", default="/", help="Group path (default: /)")
    p.add_argument("-R", "--recursive", action="store_true", help="Recurse into subgroups")
    p.add_argument("-f", "--flatten", action="store_true", help="Flatten to full paths")
    p.add_argument("--json", action="store_true", help="Print metadata as JSON")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("show", help="Show all fields of an entry")
    p.add_argument("entry", help="Entry path")
    p.add_argument("-s", "--show-protected", action="store_true",
                   help="Reveal protected fields (e.g. password)")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("remove", aliases=["rm"], help="Remove an entry")
    p.add_argument("entry", help="Entry path")
    p.add_argument("-f", "--force", action="store_true",
                   help="Allow removing an entry outside the vault group")
    p.set_defaults(func=cmd_remove)

    p = sub.add_parser("move", aliases=["mv"], help="Move an entry to another group")
    p.add_argument("entry", help="Entry path")
    p.add_argument("dest", help="Destination group")
    p.add_argument("-f", "--force", action="store_true",
                   help="Allow moving an entry outside the vault group")
    p.set_defaults(func=cmd_move)

    from .copy_command import add_copy_parser

    add_copy_parser(sub)

    p = sub.add_parser("git-credential",
                       help="git credential helper (delegates allowlisted hosts to GCM)")
    p.add_argument("op", choices=["get", "store", "erase"], help="git credential operation")
    p.set_defaults(func=cmd_git_credential)

    p = sub.add_parser("import-key", help="Import key pair into entry")
    p.add_argument("entry", help="Entry path")
    p.add_argument("key_file", help="Path to private key file (.pub must exist alongside)")
    p.add_argument("--create-only", action="store_true",
                   help="Refuse an existing entry and retain partial/unknown creation without retry")
    p.add_argument("--require-running", action="store_true",
                   help="With --create-only, require the selected service already running and unlocked")
    p.set_defaults(func=cmd_import_key)

    p = sub.add_parser("export-key", help="Export key pair from entry")
    p.add_argument("entry", help="Entry path")
    p.add_argument("dest_dir", help="Destination directory")
    p.add_argument("key_name", help="Key filename (e.g. id_ed25519)")
    p.add_argument("--exclusive", action="store_true",
                   help="Create both files exclusively in an absolute same-owner private directory")
    p.add_argument("--require-running", action="store_true",
                   help="With --exclusive, require the selected service already running and unlocked")
    p.set_defaults(func=cmd_export_key)

    p = sub.add_parser("seal",
                       help="Seal stdin (or --in FILE) under an envelope KEK -> base64")
    p.add_argument("name", help="KEK name (auto-created on first use)")
    p.add_argument("--in", dest="in_path", metavar="FILE",
                   help="Read plaintext from FILE instead of stdin ('-' = stdin)")
    p.set_defaults(func=cmd_seal)

    p = sub.add_parser("unseal",
                       help="Unseal stdin (or --in FILE) with an envelope KEK -> stdout")
    p.add_argument("name", help="KEK name")
    p.add_argument("--in", dest="in_path", metavar="FILE",
                   help="Read the sealed blob from FILE instead of stdin ('-' = stdin)")
    p.set_defaults(func=cmd_unseal)

    p = sub.add_parser("kek-list", help="List envelope KEK names")
    p.add_argument("--json", action="store_true", help="Print JSON")
    p.set_defaults(func=cmd_kek_list)

    p = sub.add_parser("which", help="Show the resolved vault context")
    p.add_argument("--json", action="store_true", help="Print JSON")
    p.set_defaults(func=cmd_which)

    p = sub.add_parser("cache-populate", help="Pre-warm the cache for a set of entries")
    p.add_argument("--entry", action="append", metavar="PATH[:FIELD]",
                   help="An entry to cache (repeatable; FIELD defaults to password)")
    p.add_argument("--manifest", help="File of 'entry | field' lines to cache")
    p.add_argument("--machine", help="Machine hint passed to cache-source extensions")
    p.add_argument("--prompt", action="store_true",
                   help="Allow an interactive unlock prompt for the fetches")
    p.add_argument("--verify", action="store_true",
                   help="Only check the entries exist (no fetch/cache)")
    p.set_defaults(func=cmd_cache_populate)

    p = sub.add_parser("cache-clear", help="Wipe the persistent on-disk credential cache")
    p.set_defaults(func=cmd_cache_clear)

    p = sub.add_parser("cache-status", help="Show persistent cache status")
    p.add_argument("--json", action="store_true", help="Print JSON")
    p.set_defaults(func=cmd_cache_status)

    register_inspect(sub)
    register_diagnostics(sub)
    register_gateway_token(sub)
    register_token_cache(sub)
    register_prepare(sub)
    register_verify(sub)
    register_password_policy(sub)

    p = sub.add_parser("vault", help="Manage named vaults")
    vault_sub = p.add_subparsers(dest="vault_command")

    vp = vault_sub.add_parser("list", help="List named vaults")
    vp.add_argument("--json", action="store_true", help="Print JSON")
    vp.set_defaults(func=cmd_vault_list)

    register_vault_registry(vault_sub)

    from .extensions import get_registry
    get_registry().apply_cli_commands(sub)

    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 1
    if args.command == "vault" and not getattr(args, "vault_command", None):
        p.print_help()
        return 1

    from configuration_context import RepositoryContextRequired

    try:
        return cast("int | None", args.func(args))
    except RepositoryContextRequired:
        from .multi_repo import missing_context_message

        print(missing_context_message(), file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main() or 0)
