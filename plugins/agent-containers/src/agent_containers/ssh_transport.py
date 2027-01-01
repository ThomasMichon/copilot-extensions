"""OpenSSH transport for trusted fleet containers.

Docker -- or a fleet's external runtime driver, whose streaming exec carries
the ``ProxyCommand`` (see ``runtime_drivers``) -- remains the lifecycle/bootstrap
boundary. Agent traffic crosses a real
OpenSSH connection to the container's ``sshd`` in inetd mode. POSIX hosts use a
direct ``ProxyCommand``; Windows uses a plugin-owned loopback byte broker so the
Docker CLI can be launched explicitly without a visible console.
"""

from __future__ import annotations

import logging
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from agent_procutil import no_window_flags
from ssh_manager import SSHConfig, build_remote_exec_args

from . import runtime_drivers
from .config import RUNTIME_DIR
from .launch_input_cleanup import abandoned_cleanup_script
from .launch_storage import (
    directory_guard,
    executable_directory,
    executable_root_for_launch_dir,
    launch_directory,
    preparation_guard,
)

log = logging.getLogger("agent-containers")

_SAFE_CONTAINER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_SAFE_USER = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_SAFE_ENV = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FULL_CONTAINER_ID = re.compile(r"^[0-9a-fA-F]{64}$")
_HOST_ALIAS_PATTERN = re.compile(
    r"^agent-container-([A-Za-z0-9][A-Za-z0-9_.-]*)-([0-9a-fA-F]{12})$"
)
_SSH_DIR = RUNTIME_DIR / "ssh"
_ENV_EXCLUDE = {"HOME", "LOGNAME", "PWD", "SHELL", "SHLVL", "USER", "_"}


def _creation_flags() -> int:
    return no_window_flags()


def _is_windows() -> bool:
    return os.name == "nt"


def _validate_target(container: str, user: str) -> None:
    if not _SAFE_CONTAINER.fullmatch(container):
        raise RuntimeError(f"Unsafe container name for SSH transport: {container!r}")
    if not _SAFE_USER.fullmatch(user):
        raise RuntimeError(f"Unsafe container user for SSH transport: {user!r}")


@contextmanager
def _prepare_lock(
    container: str,
    *,
    timeout: float = 15.0,
    poll: float = 0.05,
) -> Iterator[None]:
    """Serialize machine-key creation and per-container config publication."""
    _SSH_DIR.mkdir(parents=True, exist_ok=True)
    lock = _SSH_DIR / f"{container}.prepare.lock"
    deadline = time.monotonic() + timeout
    fd = None
    while True:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                try:
                    if time.time() - lock.stat().st_mtime > timeout * 3:
                        lock.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                raise RuntimeError(
                    f"Timed out preparing SSH transport for '{container}'"
                ) from None
            time.sleep(poll)
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)
        lock.unlink(missing_ok=True)


def _run(
    args: list[str],
    *,
    input_text: str | None = None,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    routed: subprocess.CompletedProcess[str] | None = getattr(runtime_drivers, "run_routed")(
        args, input_text=input_text, timeout=timeout,
    )
    if routed is not None:
        return routed
    try:
        if input_text is None:
            return subprocess.run(
                args,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=_creation_flags(),
            )
        # Windows text-mode pipes translate LF to CRLF. These payloads are
        # consumed by Linux shell/read and must remain byte-exact; otherwise a
        # trailing CR becomes part of a staged token or authorized key.
        completed = subprocess.run(
            args,
            input=input_text.encode("utf-8"),
            capture_output=True,
            timeout=timeout,
            creationflags=_creation_flags(),
        )
        return subprocess.CompletedProcess(
            completed.args,
            completed.returncode,
            completed.stdout.decode("utf-8", "replace"),
            completed.stderr.decode("utf-8", "replace"),
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"Required transport command not found: {args[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Transport command timed out: {args[0]}") from exc


def _ensure_host_key() -> tuple[Path, str]:
    """Return the machine-local private key and its OpenSSH public-key text."""
    with _prepare_lock("__host-key__"):
        _SSH_DIR.mkdir(parents=True, exist_ok=True)
        try:
            _SSH_DIR.chmod(0o700)
        except OSError:
            pass

        private_key = _SSH_DIR / "id_ed25519"
        ssh_keygen = shutil.which("ssh-keygen")
        if not ssh_keygen:
            raise RuntimeError("ssh-keygen is required for trusted-container SSH")

        if not private_key.exists():
            temp_key = private_key.with_name(
                f"{private_key.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
            )
            temp_public = Path(f"{temp_key}.pub")
            try:
                generated = _run([
                    ssh_keygen,
                    "-q",
                    "-t", "ed25519",
                    "-N", "",
                    "-C", "agent-containers",
                    "-f", str(temp_key),
                ])
                if generated.returncode != 0:
                    raise RuntimeError(
                        "Failed to generate the trusted-container SSH key: "
                        f"{generated.stderr.strip()}"
                    )
                os.replace(temp_key, private_key)
            finally:
                temp_key.unlink(missing_ok=True)
                temp_public.unlink(missing_ok=True)

        public = _run([ssh_keygen, "-y", "-f", str(private_key)])
        if public.returncode != 0 or not public.stdout.strip():
            raise RuntimeError(
                "Failed to read the trusted-container SSH public key: "
                f"{public.stderr.strip()}"
            )
        return private_key, public.stdout.strip()


def _container_id(container: str) -> str:
    route = runtime_drivers.owner_of(container)
    if route is not None:
        return str(route.driver.inspect(route.name, instance_id=route.instance_id)["Id"])
    inspected = _run(["docker", "inspect", "--format", "{{.Id}}", container])
    container_id = str(inspected.stdout).strip()
    if inspected.returncode != 0 or not re.fullmatch(
        r"[0-9a-fA-F]{12,64}", container_id
    ):
        raise RuntimeError(
            f"Could not resolve Docker identity for '{container}': "
            f"{inspected.stderr.strip() or inspected.stdout.strip()}"
        )
    return container_id.lower()


def _ensure_sshd_runtime_dir(exec_target: str) -> None:
    """Restore ephemeral /run/sshd after a container restart without re-projecting keys."""
    ready = _run([
        "docker", "exec", "-u", "root", exec_target,
        "sh", "-c",
        "test -d /run/sshd || "
        "{ test -x /usr/sbin/sshd && install -d -m 755 /run/sshd && /usr/sbin/sshd -t; }",
    ])
    if ready.returncode != 0:
        detail = (
            ready.stderr.strip()
            or ready.stdout.strip()
            or f"exit {ready.returncode}"
        )
        raise RuntimeError(
            f"Trusted container '{exec_target}' is not SSH-ready; "
            f"could not restore /run/sshd: {detail}"
        )


def _install_authorized_key(container: str, user: str, public_key: str) -> None:
    """Idempotently authorize the machine-local key for the configured user."""
    probe = _run([
        "docker", "exec", "-u", "root", container,
        "sh", "-c",
        "test -x /usr/sbin/sshd && command -v ssh-keygen >/dev/null && "
        "install -d -m 755 /run/sshd && ssh-keygen -A >/dev/null && "
        "/usr/sbin/sshd -t",
    ])
    if probe.returncode != 0:
        raise RuntimeError(
            f"Trusted container '{container}' is not SSH-ready; its image must "
            "provide sshd, ssh-keygen, host keys, and a valid sshd_config: "
            f"{probe.stderr.strip() or probe.stdout.strip() or f'exit {probe.returncode}'}"
        )

    prepare_script = r"""
set -eu
entry="$(getent passwd "$AGENT_CONTAINERS_SSH_USER")"
test -n "$entry"
home="$(printf '%s\n' "$entry" | cut -d: -f6)"
group="$(id -gn "$AGENT_CONTAINERS_SSH_USER")"
if awk -v home="$home" '
    $5 != "/" && (
        home == $5 ||
        index(home, $5 "/") == 1 ||
        index($5, home "/") == 1
    ) { found = 1 }
    END { exit !found }
' /proc/self/mountinfo; then
    echo "refusing SSH key projection across a mounted home path: $home" >&2
    exit 42
fi
test ! -L "$home/.ssh" || {
    echo "refusing symlinked SSH directory: $home/.ssh" >&2
    exit 43
}
install -d -m 700 -o "$AGENT_CONTAINERS_SSH_USER" -g "$group" "$home/.ssh"
test ! -L "$home/.ssh"
chown "$AGENT_CONTAINERS_SSH_USER:$group" "$home/.ssh"
chmod 700 "$home/.ssh"
"""
    prepared = _run([
        "docker", "exec", "-u", "root",
        "-e", f"AGENT_CONTAINERS_SSH_USER={user}",
        container, "sh", "-c", prepare_script,
    ])
    if prepared.returncode != 0:
        detail = (
            prepared.stderr.strip()
            or prepared.stdout.strip()
            or f"exit {prepared.returncode}"
        )
        raise RuntimeError(
            f"Failed to prepare SSH access in '{container}': {detail}"
        )

    install_script = r"""
set -eu
IFS= read -r AGENT_CONTAINERS_SSH_KEY
entry="$(getent passwd "$AGENT_CONTAINERS_SSH_USER")"
test -n "$entry"
home="$(printf '%s\n' "$entry" | cut -d: -f6)"
auth="$home/.ssh/authorized_keys"
test ! -L "$auth" || {
    echo "refusing symlinked authorized_keys: $auth" >&2
    exit 44
}
if test -e "$auth" && ! test -f "$auth"; then
    echo "refusing non-regular authorized_keys: $auth" >&2
    exit 45
fi
touch "$auth"
if ! grep -qxF "$AGENT_CONTAINERS_SSH_KEY" "$auth"; then
    if test -s "$auth"; then
        last_byte="$(tail -c 1 "$auth" | od -An -t u1 | tr -d ' ')"
        test "$last_byte" = "10" || printf '\n' >> "$auth"
    fi
    printf '%s\n' "$AGENT_CONTAINERS_SSH_KEY" >> "$auth"
fi
chmod 600 "$auth"
"""
    installed = _run([
        "docker", "exec", "-i", "-u", user,
        "-e", f"AGENT_CONTAINERS_SSH_USER={user}",
        container, "sh", "-c", install_script,
    ], input_text=public_key + "\n")
    if installed.returncode != 0:
        detail = (
            installed.stderr.strip()
            or installed.stdout.strip()
            or f"exit {installed.returncode}"
        )
        raise RuntimeError(
            f"Failed to authorize SSH access to '{container}': "
            f"{detail}"
        )


def _config_path(path: Path) -> str:
    # OpenSSH config accepts forward slashes on every supported host, including
    # Windows, and avoids treating backslashes as escapes inside quoted values.
    return str(path.resolve()).replace("\\", "/")


def _write_ssh_config(
    *,
    exec_target: str,
    container_id: str,
    user: str,
    profile_name: str,
    alias: str,
    private_key: Path,
) -> SSHConfig:
    """Render and atomically publish the shared OpenSSH config for one container."""
    proxy_port: int | None = None
    proxy_argv: list[str] = getattr(runtime_drivers, "stream_routed")([
        "docker", "exec", "-i", "-u", "root", exec_target,
        "/usr/sbin/sshd", "-i", "-e", "-o", "GatewayPorts=no",
    ])
    driven = proxy_argv[0] != "docker"
    if _is_windows() and driven:
        raise RuntimeError(
            "The SSH transport through a runtime driver is not supported "
            "on Windows hosts"
        )
    if _is_windows():
        from .docker_proxy import ensure_broker

        # Pin and serialize Windows broker creation by immutable container_id
        # so concurrent name- and ID-profile callers never race on the shared
        # endpoint file or route exec to a same-name replacement.
        with _prepare_lock(f"__broker-{container_id}__"):
            proxy_port = ensure_broker(
                container_id,
                container_id,
                _SSH_DIR / f"{container_id}.proxy.json",
            )
    config_file = _SSH_DIR / f"{profile_name}.config"
    known_hosts = _SSH_DIR / "known_hosts"
    lines = [
        f"Host {alias}",
        f"    HostName {'127.0.0.1' if proxy_port else alias}",
    ]
    if proxy_port:
        lines.extend([
            f"    Port {proxy_port}",
            f"    HostKeyAlias {alias}",
        ])
    lines.extend([
        f"    User {user}",
        f'    IdentityFile "{_config_path(private_key)}"',
        "    IdentitiesOnly yes",
        "    BatchMode yes",
        "    StrictHostKeyChecking accept-new",
        f'    UserKnownHostsFile "{_config_path(known_hosts)}"',
    ])
    proxy_command = (
        # ssh_config expands %-tokens in ProxyCommand; keep JSON literal.
        shlex.join(proxy_argv).replace("%", "%%") if driven else
        f"docker exec -i -u root {exec_target} "
        "/usr/sbin/sshd -i -e -o GatewayPorts=no"
    )
    if not proxy_port:
        lines.append(f"    ProxyCommand {proxy_command}")
    lines.extend([
        "    LogLevel ERROR",
        "",
    ])
    content = "\n".join(lines)
    # Defensive read-back (#2042): a rendered profile missing IdentityFile
    # silently falls back to ssh's default key discovery, which may pick
    # the wrong key (or none) for an external consumer that connects via
    # this config file directly rather than through the in-process
    # SSHConfig.identity_file this function also returns. Catch that class
    # of regression at render time rather than only at connect time.
    if f'IdentityFile "{_config_path(private_key)}"' not in content:
        raise RuntimeError(
            f"Rendered SSH profile for '{alias}' is missing its "
            "IdentityFile entry -- refusing to write an unusable profile"
        )
    try:
        current = config_file.read_text(encoding="utf-8")
    except OSError:
        current = ""
    if current != content:
        temp = config_file.with_name(
            f"{config_file.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        temp.write_text(content, encoding="utf-8")
        try:
            temp.chmod(0o600)
        except OSError:
            pass
        os.replace(temp, config_file)
    return SSHConfig(
        host_alias=alias,
        user=user,
        identity_file=str(private_key),
        config_file=str(config_file),
        # Surfaced explicitly (not just embedded in the rendered config file's
        # text) so a Windows caller (ssh_manager.create_ssh_subprocess) can
        # detect it and route the ProxyCommand child through its windowless
        # broker instead of letting OpenSSH spawn it directly -- a plain
        # ``-F config_file`` consumer has no cheap way to see a file-embedded
        # ProxyCommand without shelling out to ``ssh -G`` itself.
        proxy_command=None if proxy_port else proxy_command,
    )


def prepare_ssh_config(container: str, user: str) -> SSHConfig:
    """Provision trusted-container SSH access and return its shared config."""
    _validate_target(container, user)
    with _prepare_lock(container):
        private_key, public_key = _ensure_host_key()
        _install_authorized_key(container, user, public_key)
        container_id = _container_id(container)
        alias = f"agent-container-{container}-{container_id[:12]}"
        return _write_ssh_config(
            exec_target=container,
            container_id=container_id,
            user=user,
            profile_name=container,
            alias=alias,
            private_key=private_key,
        )


def refresh_ssh_config(
    exec_target: str,
    container_id: str,
    user: str,
    *,
    profile_name: str | None = None,
    expected_host_alias: str | None = None,
) -> SSHConfig:
    """Ensure the live SSH broker/config for a verified container incarnation.

    Separates cheap broker renewal from full key/sshd projection: when the
    machine key and rendered config already exist, refreshes only the Windows
    loopback broker and atomic config file without running ``docker exec`` key
    projection. Preserves the recorded ``HostKeyAlias`` and profile filename
    when ``expected_host_alias`` matches ``container_id[:12]`` while pinning
    all execution and broker dials to the immutable ``exec_target`` /
    ``container_id``.
    """
    _validate_target(exec_target, user)
    if not _FULL_CONTAINER_ID.fullmatch(container_id):
        raise RuntimeError(f"Invalid container ID for SSH refresh: {container_id!r}")
    normalized_id = container_id.lower()
    if expected_host_alias is not None:
        match = _HOST_ALIAS_PATTERN.fullmatch(expected_host_alias)
        if not match:
            raise RuntimeError(
                f"Invalid container SSH host alias for refresh: {expected_host_alias!r}"
            )
        if match.group(2).lower() != normalized_id[:12]:
            raise RuntimeError(
                f"Container SSH host alias '{expected_host_alias}' does not match "
                f"container identity '{normalized_id[:12]}'"
            )
        effective_profile = match.group(1)
        alias = f"agent-container-{effective_profile}-{normalized_id[:12]}"
    else:
        effective_profile = profile_name or exec_target
        _validate_target(effective_profile, user)
        alias = f"agent-container-{effective_profile}-{normalized_id[:12]}"

    with _prepare_lock(effective_profile):
        private_key = _SSH_DIR / "id_ed25519"
        config_file = _SSH_DIR / f"{effective_profile}.config"
        if not private_key.is_file() or not config_file.is_file():
            private_key, public_key = _ensure_host_key()
            _install_authorized_key(exec_target, user, public_key)
        else:
            _ensure_sshd_runtime_dir(exec_target)
        return _write_ssh_config(
            exec_target=exec_target,
            container_id=normalized_id,
            user=user,
            profile_name=effective_profile,
            alias=alias,
            private_key=private_key,
        )


def container_environment(container: str, user: str) -> dict[str, str]:
    """Read the trusted container's effective non-session environment."""
    _validate_target(container, user)
    result = _run(["docker", "exec", "-u", user, container, "env", "-0"])
    if result.returncode != 0:
        raise RuntimeError(
            f"Could not read the environment in '{container}': "
            f"{result.stderr.strip() or f'exit {result.returncode}'}"
        )
    values: dict[str, str] = {}
    for item in result.stdout.split("\0"):
        if "=" not in item:
            continue
        name, value = item.split("=", 1)
        if _SAFE_ENV.fullmatch(name) and name not in _ENV_EXCLUDE:
            values[name] = value
    return values


def _remote_home(container: str, user: str) -> str:
    resolved = _run([
        "docker", "exec", "-u", user,
        "-e", f"AGENT_CONTAINERS_SSH_USER={user}",
        container,
        "sh", "-c",
        "getent passwd \"$AGENT_CONTAINERS_SSH_USER\" | cut -d: -f6",
    ])
    home = str(resolved.stdout).strip()
    if resolved.returncode != 0 or not home.startswith("/") or "\n" in home:
        raise RuntimeError(
            f"Could not resolve the home directory for '{user}' in "
            f"'{container}': {resolved.stderr.strip() or resolved.stdout.strip()}"
        )
    return home


def write_remote_env(container: str, user: str, values: dict[str, str]) -> str | None:
    """Write launch-only environment values through stdin, never argv."""
    if not values:
        return None
    _validate_target(container, user)
    invalid = sorted(name for name in values if not _SAFE_ENV.fullmatch(name))
    if invalid:
        raise RuntimeError(f"Unsafe environment names for SSH launch: {invalid}")
    launch_dir = launch_directory(user)
    remote_path = f"{launch_dir}/{uuid.uuid4().hex}.env"
    payload = "".join(
        f"export {name}={shlex.quote(value)}\n"
        for name, value in sorted(values.items())
    )
    name = shlex.quote(remote_path.rsplit("/", 1)[1])
    written = _run([
        "docker", "exec", "-i", "-u", user, container,
        "sh", "-c",
        preparation_guard(user) +
        abandoned_cleanup_script(launch_dir, executable_root_for_launch_dir(launch_dir)) + "\n" +
        # noclobber (`set -C`) only refuses to overwrite an *existing regular
        # file*; POSIX explicitly excludes special files (e.g. /dev/null) and
        # symlinks from that protection, so a pre-placed symlink to a
        # nonregular target would silently consume stdin and still report
        # success. Refuse any pre-existing leaf, of any kind, first.
        f"if test -e {name} || test -L {name}; then "
        "echo 'refusing to overwrite an existing launch destination' >&2; exit 1; fi\n"
        f"set -C; cat > {name}",
    ], input_text=payload)
    if written.returncode != 0:
        raise RuntimeError(
            f"Failed to stage the SSH launch environment in '{container}': "
            f"{written.stderr.strip()}"
        )
    return remote_path


def cleanup_remote_env(container: str, user: str, remote_path: str | None) -> bool:
    if not remote_path:
        return True
    _validate_target(container, user)
    executable = executable_directory(remote_path)
    try:
        in_ram = remote_path.startswith(launch_directory(user) + "/")
        parent = posixpath.dirname(remote_path)
        guard = directory_guard(parent, require_ram=in_ram, missing_ok=True)
        executable_parent = posixpath.dirname(executable)
        if executable_parent != parent:
            guard += directory_guard(executable_parent, require_ram=False, missing_ok=True)
        # The root guards above only validate the storage roots; the
        # per-launch `<uuid>.env.d` scopes below are what the `rm -f` below
        # actually deletes into, so a symlinked scope must be refused here
        # too, before any deletion follows it.
        auth_directory = remote_path + ".d"
        guard += directory_guard(auth_directory, require_ram=in_ram, missing_ok=True)
        if executable != auth_directory:
            guard += directory_guard(executable, require_ram=False, missing_ok=True)
        checked = _run([
            "docker", "exec", "-u", user, container, "sh", "-c", guard,
        ])
        if checked.returncode:
            log.warning("Refusing unsafe SSH launch cleanup storage in %s", container)
            return False
        result = _run([
            "docker", "exec", "-u", user, container,
            "rm", "-f", remote_path,
            executable + "/copilot",
            remote_path + ".d/auth.env", executable + "/result.json",
            executable + "/consumed", executable + "/active.pid",
            executable + "/active.pid.tmp",
        ])
        _run([
            "docker", "exec", "-u", user, container,
            "sh", "-c",
            f"rmdir {shlex.quote(remote_path + '.d')} 2>/dev/null || true; "
            f"rmdir {shlex.quote(executable)} 2>/dev/null || true",
        ])
    except RuntimeError as exc:
        log.warning("Could not clean SSH launch environment in %s: %s", container, exc)
        return False
    if result.returncode != 0:
        log.warning(
            "Could not clean SSH launch environment in %s: %s",
            container,
            result.stderr.strip(),
        )
        return False
    return True


def cleanup_remote_envs(container: str, user: str) -> None:
    """Remove abandoned launch-only env files before preparing a new launch."""
    _validate_target(container, user)
    launch_dir = launch_directory(user)
    result = _run([
        "docker", "exec", "-u", user, container,
        "sh", "-c",
        preparation_guard(user) +
        abandoned_cleanup_script(launch_dir, executable_root_for_launch_dir(launch_dir)),
    ])
    if result.returncode != 0:
        raise RuntimeError(
            f"Could not clear abandoned SSH launch environments in "
            f"'{container}': {result.stderr.strip() or result.stdout.strip()}"
        )


def build_remote_command(acp_command: str, remote_env: str | None) -> str:
    """Build the remote shell command without embedding credential values."""
    inner = acp_command
    if remote_env:
        path = shlex.quote(remote_env)
        inner = f". {path}; rm -f {path}; {acp_command}"
    # sshd asks the account's login shell to interpret the remote command.
    # Keep that outer command shell-agnostic; all POSIX staging syntax belongs
    # inside the Bash process the fleet contract already requires.
    return f"exec bash -lc {shlex.quote(inner)}"


def build_ssh_command(
    config: SSHConfig,
    remote_command: str,
    *,
    reverse_forwards: list[str] | None = None,
    pty: bool = False,
) -> list[str]:
    """Build the shared OpenSSH remote-exec argv for the ACP stdio channel.

    ``pty=True`` requests a real PTY (used by the venue `copilot` verb, whose
    remote command attaches an interactive tmux session -- an ordinary ACP
    stdio dispatch never sets this).
    """
    if not shutil.which("ssh"):
        raise RuntimeError("ssh is required for trusted-container transport")
    return build_remote_exec_args(
        config,
        remote_command,
        reverse_forwards=reverse_forwards,
        pty=pty,
    )
