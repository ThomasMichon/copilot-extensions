"""Admit an exact tagged OCI archive copy before adapting Skopeo's host-only lookup."""

from __future__ import annotations

import argparse
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

from agent_procutil import no_window_kwargs

from .registry_bindings import Binding, RegistryError, select_binding, tagged_reference
from .registry_credential import BROKER_ENV, BROKER_PREFIX, HELPER, KEY_LIMIT, credential_json


def _skopeo() -> Path:
    for candidate in (Path("/usr/bin/skopeo"), Path("/usr/local/bin/skopeo")):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    raise RegistryError("A system Skopeo executable is required")


def _helper() -> Path:
    helper = Path(sys.executable).absolute().with_name(HELPER)
    if not helper.is_file() or not os.access(helper, os.X_OK):
        raise RegistryError("Credential helper missing from the selected Vault installation")
    return helper


def _archive(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise RegistryError("Expected an absolute local OCI archive path")
    path = path.resolve(strict=True)
    if not path.is_file() or ":" in str(path) or any(ord(char) < 32 for char in str(path)):
        raise RegistryError("Expected an unambiguous regular OCI archive file")
    return path


def _configuration(root: Path, binding: Binding) -> Path:
    config_dir = root / ".config" / "containers"
    config_dir.mkdir(parents=True)
    (config_dir / "registries.conf").write_text(
        'credential-helpers = ["containers-auth.json"]\n', encoding="utf-8",
    )
    auth_file = root / "auth.json"
    auth_file.write_text(
        json.dumps({"auths": {}, "credHelpers": {binding.repository.authority: "agent-vault"}}),
        encoding="utf-8",
    )
    return auth_file


def _direct_child(connection: socket.socket, copier_pid: int) -> bool:
    if sys.platform != "linux":
        return False
    peer_format = "3i"
    peer = connection.getsockopt(
        socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize(peer_format),
    )
    pid, uid, _gid = struct.unpack(peer_format, peer)
    if uid != os.geteuid() or pid <= 0:
        return False
    try:
        status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(line.split() == ["PPid:", str(copier_pid)] for line in status.splitlines())


def _serve(
    listener: socket.socket,
    copier: subprocess.Popen[bytes],
    binding: Binding,
    *,
    cache_only: bool,
) -> None:
    key = binding.repository.authority.encode("ascii")
    response: bytes | None = None
    while copier.poll() is None:
        try:
            connection, _ = listener.accept()
        except TimeoutError:
            continue
        try:
            with connection:
                # The address is not authority: require the actual copier's direct child.
                if not _direct_child(connection, copier.pid):
                    continue
                connection.settimeout(2.0)
                with connection.makefile("rb") as stream:
                    if stream.read(KEY_LIMIT + 1) != key:
                        continue
                if response is None:
                    response = credential_json(binding, key.decode("ascii"), cache_only=cache_only)
                connection.sendall(response)
        except OSError:
            continue
    if copier.returncode != 0:
        raise RegistryError("Skopeo copy failed; verify destination state before retrying")
    if response is None:
        raise RegistryError("Skopeo did not use the bound credential; verify destination state")


def _admit(source: str, destination: str) -> tuple[Binding, Path]:
    target, tag = tagged_reference(destination)
    binding = select_binding(target)
    if tag != binding.copy_tag or target.authority in {"docker.io", "index.docker.io"}:
        raise RegistryError("Destination is not the binding's admitted tagged repository")
    return binding, _archive(source)


def copy(source: str, destination: str, *, cache_only: bool = False) -> None:
    if sys.platform != "linux":
        raise RegistryError("Scoped Skopeo copy requires Linux process-peer verification")
    binding, archive = _admit(source, destination)
    binary, helper = _skopeo(), _helper()
    address = BROKER_PREFIX + uuid.uuid4().hex

    with (
        tempfile.TemporaryDirectory(prefix="vault-registry-") as directory,
        socket.socket(socket.AF_UNIX) as listener,
    ):
        root = Path(directory)
        auth_file = _configuration(root, binding)
        listener.bind("\0" + address)
        listener.listen(4)
        listener.settimeout(0.1)
        argv = [
            str(binary), "--registries.d", str(root), "--tmpdir", str(root), "copy",
            "--all", "--preserve-digests", "--dest-tls-verify=true",
            "--dest-authfile", str(auth_file), f"oci-archive:{archive}", f"docker://{destination}",
        ]
        env = {
            "PATH": str(helper.parent), "HOME": str(root),
            "XDG_CONFIG_HOME": str(root / ".config"),
            "XDG_RUNTIME_DIR": str(root), "TMPDIR": str(root), BROKER_ENV: address,
        }
        # Child output can include registry-controlled text; never forward it.
        with subprocess.Popen(  # noqa: S603 - fixed system executable and admitted operands
            argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, **no_window_kwargs(),
        ) as copier:
            try:
                _serve(listener, copier, binding, cache_only=cache_only)
            finally:
                if copier.poll() is None:
                    copier.terminate()
                    try:
                        copier.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        copier.kill()


def _command(args: argparse.Namespace) -> int:
    try:
        if args.dry_run:
            if sys.platform != "linux":
                raise RegistryError("Scoped Skopeo copy requires Linux process-peer verification")
            _, archive = _admit(args.archive, args.destination)
            print(json.dumps({
                "dry_run": True,
                "source": f"oci-archive:{archive}",
                "destination": f"docker://{args.destination}",
                "copier": "skopeo",
                "all": True,
                "preserve_digests": True,
                "tls_verify": True,
                "cache_only": args.cache_only,
            }))
            return 0
        copy(args.archive, args.destination, cache_only=args.cache_only)
    except RegistryError as error:
        print(str(error), file=sys.stderr)
        return 1
    except Exception:
        print("Registry copy failed; verify destination state before retrying", file=sys.stderr)
        return 1
    print("Skopeo completed the digest-preserving registry copy")
    return 0


def add_commands(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    command = sub.add_parser(
        "registry-copy", help="Copy an OCI archive to an owner-bound tagged repository",
        allow_abbrev=False,
    )
    command.add_argument(
        "-n", "--dry-run", action="store_true", help="Validate and preview the copy",
    )
    command.add_argument(
        "--cache-only", action="store_true", help="Do not contact the Vault service",
    )
    command.add_argument("archive", help="Absolute path of the retained OCI archive")
    command.add_argument("destination", help="Fully qualified registry/repository:tag")
    command.set_defaults(func=_command)
