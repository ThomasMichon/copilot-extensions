"""Launch one detached v2 Session Host and print its ready line (design 6.1).

The bridge runs ``--launch-v2`` through one transport exec with the launch
secret on stdin. This foreground process checks that it runs on the recorded
far-side instance, reads the secret, and forks once. The child becomes the
Host (:mod:`.launch_v2_host`); the foreground relays the child's one-line
reply as ``CDH-READY {...}`` and exits, leaving the Host detached.

Only the standard library and :mod:`.host_registration` are imported here, so
the foreground does not pay for the Host's imports. A refusal prints one
value-free error line: ``fenced`` exits 3, ``busy`` exits 4 and any other
failure exits 2.
"""

from __future__ import annotations

import json
import os
import re
import select
import sys
import time
from collections.abc import Sequence
from typing import NamedTuple

from . import host_registration as reg

if sys.platform == "win32":  # pragma: no cover - the v2 far side is POSIX-only
    raise ImportError("--launch-v2 requires a POSIX far side")

READY = "copilot-driver.host-ready"
LAUNCH_ERROR = "copilot-driver.host-launch-error"
READY_PREFIX = "CDH-READY "
LAUNCH_ENV = "AGENT_BRIDGE_LAUNCH_ID"
SECRET_TIMEOUT = 5.0
SECRET_CAP = 66
READY_TIMEOUT = 60.0
MAX_REPLY_BYTES = 4096
EXIT_FAILED = 2
_EXIT_CODES = {"fenced": 3, "busy": 4}
_SECRET = re.compile(rb"[0-9a-f]{64}\n")
_CODE = re.compile(r"[a-z][a-z-]{0,39}")
_REPLY_KEYS = frozenset({"port", "host_pid", "host_start_ticks", "host_sid"})


class LaunchRequest(NamedTuple):
    session_id: str
    launch_id: str
    recorded: dict[str, object]
    cwd: str | None
    policy_context: str | None
    child_argv: list[str]


def parse_request(argv: Sequence[str]) -> LaunchRequest:
    """Parse the arguments after ``--launch-v2``; refuse anything else."""
    args = list(argv)
    if "--" not in args:
        raise reg.RegistrationError("bad-arguments")
    split = args.index("--")
    options, child_argv = args[:split], args[split + 1:]
    if not child_argv:
        raise reg.RegistrationError("bad-arguments")
    # argparse keeps the last of a repeated option; refuse instead.
    flags = [arg.partition("=")[0] for arg in options if arg.startswith("-")]
    if len(flags) != len(set(flags)):
        raise reg.RegistrationError("bad-arguments")
    parser = reg._Parser(add_help=False, allow_abbrev=False)
    parser.add_argument("--session", required=True, type=reg._matching(reg._SID))
    for flag, pattern in (
        ("--launch-id", reg._HEX32), ("--boot-id", reg._UUID),
        ("--pidns", reg._PIDNS), ("--dir-token", reg._HEX32),
    ):
        parser.add_argument(flag, required=True, type=reg._matching(pattern))
    parser.add_argument("--init-start", required=True, type=reg._init_start_arg)
    parser.add_argument("--cwd", default=None)
    parser.add_argument("--repository-policy-context", default=None)
    parsed = parser.parse_args(options)
    recorded: dict[str, object] = {
        "boot_id": parsed.boot_id, "pidns": parsed.pidns,
        "init_start": parsed.init_start, "dir_token": parsed.dir_token,
    }
    return LaunchRequest(
        parsed.session, parsed.launch_id, recorded, parsed.cwd,
        parsed.repository_policy_context, child_argv,
    )


def read_secret(fd: int = 0, *, timeout: float = SECRET_TIMEOUT) -> str:
    """Read stdin to EOF: exactly 64 lowercase hex digits and one newline."""
    deadline = time.monotonic() + timeout
    data = b""
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                raise reg.RegistrationError("bad-secret")
            chunk = os.read(fd, SECRET_CAP + 1 - len(data))
            if not chunk:
                break
            data += chunk
            if len(data) > SECRET_CAP:
                raise reg.RegistrationError("bad-secret")
    except (OSError, ValueError):
        raise reg.RegistrationError("bad-secret") from None
    if not _SECRET.fullmatch(data):
        raise reg.RegistrationError("bad-secret")
    return data[:-1].decode("ascii")


def _read_reply(fd: int, timeout: float) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    data = b""
    while b"\n" not in data:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
            raise reg.RegistrationError("ready-timeout")
        chunk = os.read(fd, MAX_REPLY_BYTES + 1 - len(data))
        if not chunk:
            break
        data += chunk
        if len(data) > MAX_REPLY_BYTES:
            raise reg.RegistrationError("host-failed")
    line, newline, _rest = data.partition(b"\n")
    try:
        value = json.loads(line.decode("ascii")) if newline else None
    except (UnicodeDecodeError, ValueError):
        value = None
    if not isinstance(value, dict):
        raise reg.RegistrationError("host-failed")
    error = value.get("error")
    if set(value) == {"error"} and isinstance(error, str) and _CODE.fullmatch(error):
        raise reg.RegistrationError(error)
    if set(value) != _REPLY_KEYS or not all(
        type(value[key]) is int and value[key] > 0 for key in _REPLY_KEYS
    ):
        raise reg.RegistrationError("host-failed")
    return value


def _fork_host(dirfd: int, request: LaunchRequest, secret: str) -> dict[str, object]:
    for stream in (sys.stdout, sys.stderr):
        stream.flush()
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:  # pragma: no cover - runs in the forked Host
        status = EXIT_FAILED
        try:
            os.close(read_fd)
            from .launch_v2_host import run_child

            status = run_child(dirfd, request, secret, write_fd)
        except BaseException:
            status = EXIT_FAILED
        finally:
            os._exit(status)
    os.close(write_fd)
    try:
        return _read_reply(read_fd, READY_TIMEOUT)
    finally:
        os.close(read_fd)


def launch(argv: Sequence[str]) -> dict[str, object]:
    """Check the instance, read the secret, fork the Host; return the ready reply."""
    request = parse_request(argv)
    with reg.session_dir(request.session_id, create=False) as dirfd:
        if dirfd is None:
            raise reg.RegistrationError("instance-mismatch")
        if not reg.local_filesystem(dirfd):
            raise reg.RegistrationError("unsupported-filesystem")
        if not reg.same_instance(reg.instance_check(dirfd), request.recorded):
            raise reg.RegistrationError("instance-mismatch")
        secret = read_secret()
        reply = _fork_host(dirfd, request, secret)
    return {
        "contract": READY, "version": reg.VERSION, "launch_id": request.launch_id,
        "boot_id": request.recorded["boot_id"], **reply,
    }


def main(argv: Sequence[str]) -> int:
    """Run ``--launch-v2``; print the ready line, or one error line."""
    try:
        line, status = READY_PREFIX + _encode(launch(argv)), 0
    except reg.RegistrationError as error:
        code = error.code
        line = _encode({"contract": LAUNCH_ERROR, "version": reg.VERSION, "error": code})
        status = _EXIT_CODES.get(code, EXIT_FAILED)
    except OSError:
        line = _encode({"contract": LAUNCH_ERROR, "version": reg.VERSION, "error": "io-error"})
        status = EXIT_FAILED
    sys.stdout.write(line + "\n")
    sys.stdout.flush()
    return status


def _encode(value: dict[str, object]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))
