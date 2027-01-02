"""Bridge-side contracts for the far-side Session Host v2 (design sections 5 and 6).

One strict parser per far-side reply (the registration subcommands, the
ready line and the launch-error line) and the command builders for those
subcommands. :mod:`.far_side_client` holds the handshake client.

The bridge runs on Windows too, while the driver-core producers of these
contracts are POSIX-only modules, so the patterns and bounds are mirrored
here rather than imported. Every reply is decoded with ``strict_loads``,
must have exactly its contract's keys, and is type-checked with ``bool``
never accepted as an ``int``. Every failure is a :class:`FarSideError` whose
code never carries the rejected input or the launch secret.

The secret is never placed in a command line: :func:`launch_command` takes
no secret, and the caller passes :func:`launch_input` on stdin.
"""

from __future__ import annotations

import re
import secrets
import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from agent_remote_driver.session_host import host_auth
from agent_remote_driver.session_host.strict_json import StrictJsonError, strict_loads

VERSION = 2
REGISTRATION = "copilot-driver.host-registration"
REGISTRATION_LIST = "copilot-driver.host-registration-list"
PREPARE = "copilot-driver.host-prepare"
FENCE = "copilot-driver.host-fence"
IDENTITY = "copilot-driver.host-identity"
REGISTRATION_ERROR = "copilot-driver.host-registration-error"
READY = "copilot-driver.host-ready"
LAUNCH_ERROR = "copilot-driver.host-launch-error"
READY_PREFIX = "CDH-READY "

REGISTRATION_ERRORS = frozenset({
    "bad-arguments", "bad-session", "home-unavailable", "unsafe-directory",
    "unsupported-filesystem", "instance-unreadable", "bad-claim",
    "bad-registration", "bad-launch", "io-error",
})
# ``--launch-v2`` reports the registration codes too (it opens the session dir
# and claims through the same module); any other code reads as ``unknown``.
LAUNCH_ERRORS = REGISTRATION_ERRORS | frozenset({
    "instance-mismatch", "bad-secret", "policy-refused", "no-subreaper", "busy",
    "fenced", "host-failed", "ready-timeout",
})
FENCE_RESULTS = frozenset({"fenced", "claimed", "unknown"})
# Exit codes of the far-side commands: 0 with a reply, 2 with an error, and
# for ``--launch-v2`` 3 when the launch was fenced and 4 when a Host is busy.
_REPLY_EXIT = 0
_ERROR_EXIT = 2
_LAUNCH_EXIT = {"fenced": 3, "busy": 4}

MAX_REPLY_BYTES = 1 << 20
MAX_LINE_BYTES = 4096
MAX_PID = 1 << 22
MAX_TICKS = (1 << 63) - 1
INITIAL_PIDNS = "pid:[4026531836]"

_SID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}")
_HEX32 = re.compile(r"[0-9a-f]{32}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_PIDNS = re.compile(r"pid:\[[0-9]{1,20}\]")

_INSTANCE_KEYS = frozenset({"boot_id", "pidns", "init_start", "dir_token", "machine_id"})
_HINT_KEYS = frozenset({
    "contract", "version", "session_id", "launch_id", "port",
    "host_pid", "host_start_ticks", "host_sid", "boot_id",
})
_HOST_CLAIM_KEYS = frozenset({
    "kind", "host_pid", "host_start_ticks", "host_sid", "boot_id", "pidns", "init_start",
})
_PREPARE_KEYS = frozenset({
    "contract", "version", "uid", "instance", "hints", "claims", "unreadable", "complete",
})
_LIST_KEYS = frozenset({"contract", "version", "instance", "hints", "claims"})
_READY_KEYS = frozenset({
    "contract", "version", "launch_id", "boot_id", "port", "host_pid",
    "host_start_ticks", "host_sid",
})


class FarSideError(Exception):
    """A value-free failure: a far-side reply or exchange the bridge refuses."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class FarSideRefusal(FarSideError):
    """The far side answered with its own error contract and ``code``."""


def _int_in(value: object, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _str_match(value: object, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _str_in(value: object, allowed: frozenset[str]) -> bool:
    """Whether ``value`` is one of ``allowed``; any non-string, hashable or not, is not."""
    return isinstance(value, str) and value in allowed


def _require(ok: bool, code: str = "bad-reply") -> None:
    if not ok:
        raise FarSideError(code)


def _obj(value: object, keys: frozenset[str] | None = None) -> dict[str, Any]:
    """``value`` as a JSON object, with exactly ``keys`` when given."""
    if not isinstance(value, dict) or (keys is not None and set(value) != keys):
        raise FarSideError("bad-reply")
    return value


def _arr(value: object) -> list[Any]:
    if not isinstance(value, list):
        raise FarSideError("bad-reply")
    return value


# -- generation and argument helpers -------------------------------------------


def new_launch_id() -> str:
    return secrets.token_hex(16)


def new_launch_secret() -> str:
    """The 32-byte launch secret as 64 hex digits; store it only in the 0600 index."""
    return secrets.token_hex(32)


def new_fence_token() -> str:
    return secrets.token_hex(16)


def make_auth(secret_hex: str, session_id: str, launch_id: str) -> host_auth.HostAuth:
    """The handshake key bound to ``session_id`` and ``launch_id``."""
    _require(_str_match(secret_hex, _HEX64), "bad-secret")
    _require(_str_match(session_id, _SID) and _str_match(launch_id, _HEX32), "bad-arguments")
    return host_auth.HostAuth(key=bytes.fromhex(secret_hex), sid=session_id, launch_id=launch_id)


def expected_identity(
    *, port: int, host_pid: int, host_start_ticks: int, boot_id: str,
    host_generation: str | None = None,
) -> host_auth.HostIdentity:
    """What the bridge expects ``mac_h`` to bind, from far-side integers.

    Replies carry the start ticks as an integer; the Host binds its decimal text.
    """
    _require(
        _int_in(port, 1, 65535) and _int_in(host_pid, 2, MAX_PID)
        and _int_in(host_start_ticks, 0, MAX_TICKS) and _str_match(boot_id, _UUID)
        and (host_generation is None or _str_match(host_generation, _HEX32)),
        "bad-arguments",
    )
    return host_auth.HostIdentity(
        port=port, host_pid=host_pid, host_start_ticks=str(host_start_ticks),
        boot_id=boot_id, host_generation=host_generation,
    )


def supports_v2(support: object) -> bool:
    """Whether a parsed ``--support-json`` reply offers v2 auth and registration."""
    if not isinstance(support, dict):
        return False
    auth, registration = support.get("host_auth"), support.get("registration")
    return (
        isinstance(auth, list) and all(type(item) is int for item in auth) and 2 in auth
        and type(registration) is int and registration == VERSION
    )


# -- instance -------------------------------------------------------------------


def parse_instance(value: object) -> dict[str, object]:
    """An ``instance_check`` object, copied; its fields may be unreadable (null)."""
    value = _obj(value, _INSTANCE_KEYS)
    init_start = value["init_start"]
    _require(
        (value["boot_id"] is None or _str_match(value["boot_id"], _UUID))
        and (value["pidns"] is None or _str_match(value["pidns"], _PIDNS))
        and (init_start is None or _int_in(init_start, 0, MAX_TICKS))
        and (value["dir_token"] is None or _str_match(value["dir_token"], _HEX32))
        and (value["machine_id"] == "" or _str_match(value["machine_id"], _HEX32))
    )
    return {key: value[key] for key in sorted(_INSTANCE_KEYS)}


def same_instance(current: Mapping[str, object], recorded: Mapping[str, object]) -> bool:
    """The far side's rule: boot id, PID namespace, PID 1 start and dir token equal."""
    for key, pattern in (("boot_id", _UUID), ("pidns", _PIDNS), ("dir_token", _HEX32)):
        if not _str_match(current.get(key), pattern) or current.get(key) != recorded.get(key):
            return False
    a, b = current.get("init_start", False), recorded.get("init_start", False)
    if a is None or b is None:
        return a is None and b is None
    return _int_in(a, 0, MAX_TICKS) and _int_in(b, 0, MAX_TICKS) and a == b


def instance_scope(instance: Mapping[str, object], *, private_pid_mode: bool) -> str:
    """``"start"`` only when PID 1 restarts with the instance; else ``"weak"``."""
    pidns = instance.get("pidns")
    start = (
        _int_in(instance.get("init_start"), 0, MAX_TICKS)
        and _str_match(pidns, _PIDNS) and pidns != INITIAL_PIDNS and private_pid_mode
    )
    return "start" if start else "weak"


# -- registration entries -------------------------------------------------------


def _parse_hint(value: object, session_id: str) -> dict[str, object]:
    value = _obj(value, _HINT_KEYS)
    _require(
        value["contract"] == REGISTRATION and _int_in(value["version"], VERSION, VERSION)
        and value["session_id"] == session_id and _str_match(value["launch_id"], _HEX32)
        and _int_in(value["port"], 1, 65535) and _int_in(value["host_pid"], 2, MAX_PID)
        and _int_in(value["host_start_ticks"], 0, MAX_TICKS)
        and _int_in(value["host_sid"], 2, MAX_PID) and _str_match(value["boot_id"], _UUID)
    )
    return dict(value)


def _parse_claim_body(value: object) -> dict[str, object]:
    value = _obj(value)
    if value.get("kind") == "fence":
        _require(set(value) == {"kind", "token"} and _str_match(value["token"], _HEX32))
    else:
        _require(
            value.get("kind") == "host" and set(value) == _HOST_CLAIM_KEYS
            and _int_in(value["host_pid"], 2, MAX_PID)
            and _int_in(value["host_start_ticks"], 0, MAX_TICKS)
            and _int_in(value["host_sid"], 2, MAX_PID)
            and _str_match(value["boot_id"], _UUID) and _str_match(value["pidns"], _PIDNS)
            and (value["init_start"] is None or _int_in(value["init_start"], 0, MAX_TICKS))
        )
    return dict(value)


def _parse_claim(value: object) -> dict[str, object]:
    value = _obj(value, frozenset({"launch_id", "body"}))
    _require(_str_match(value["launch_id"], _HEX32))
    return {"launch_id": value["launch_id"], "body": _parse_claim_body(value["body"])}


def _unique_list(
    value: object, parse: Callable[[object], dict[str, object]],
) -> tuple[dict[str, object], ...]:
    items = tuple(parse(item) for item in _arr(value))
    ids = [item["launch_id"] for item in items]
    _require(len(ids) == len(set(ids)))
    return items


# -- registration replies -------------------------------------------------------


def _reply(returncode: int, stdout: str | bytes, contract: str) -> dict[str, Any]:
    """The last non-empty stdout line as ``contract``'s reply.

    Output from shell startup files precedes the reply, so only the last line
    is read. A valid registration-error reply raises :class:`FarSideRefusal`.
    """
    line = _last_line(stdout, lambda text: bool(text.strip()))
    if line is None:
        raise FarSideError("no-reply")
    _require(_within(line, MAX_REPLY_BYTES))
    try:
        value = _obj(strict_loads(line))
    except StrictJsonError:
        raise FarSideError("bad-reply") from None
    if value.get("contract") == REGISTRATION_ERROR:
        _require(
            set(value) == {"contract", "version", "error"}
            and _int_in(value["version"], VERSION, VERSION)
            and _str_in(value["error"], REGISTRATION_ERRORS) and returncode == _ERROR_EXIT
        )
        raise FarSideRefusal(value["error"])
    _require(
        value.get("contract") == contract and _int_in(value.get("version"), VERSION, VERSION)
        and returncode == _REPLY_EXIT
    )
    return value


def _last_line(stdout: str | bytes, accept: Callable[[str], bool]) -> str | None:
    """The last stdout line ``accept`` selects; None if none, or not UTF-8."""
    if isinstance(stdout, bytes):
        try:
            stdout = stdout.decode("utf-8")
        except UnicodeError:
            return None
    for line in reversed(stdout.splitlines()):
        if accept(line):
            return line
    return None


def _within(line: str, cap: int) -> bool:
    return len(line.encode("utf-8")) <= cap


@dataclass(frozen=True)
class Prepared:
    """A ``--prepare-launch`` reply: the instance and what the session dir holds."""

    uid: int
    instance: dict[str, object]
    hints: tuple[dict[str, object], ...]
    claims: tuple[dict[str, object], ...]
    unreadable: tuple[str, ...]
    complete: bool


@dataclass(frozen=True)
class Listing:
    """A ``--list-registrations`` reply; unreadable entries are skipped."""

    instance: dict[str, object]
    hints: tuple[dict[str, object], ...]
    claims: tuple[dict[str, object], ...]


@dataclass(frozen=True)
class Fence:
    """A ``--fence-launch`` reply. Only ``fenced`` proves this token's claim."""

    result: str
    instance: dict[str, object] | None


@dataclass(frozen=True)
class Identity:
    """A ``--identity`` reply: the far side's boot and machine ids."""

    boot_id: str | None
    machine_id: str


def parse_prepare(returncode: int, stdout: str | bytes, *, session_id: str) -> Prepared:
    value = _reply(returncode, stdout, PREPARE)
    _require(set(value) == _PREPARE_KEYS)
    instance = parse_instance(value["instance"])
    # The far side refuses with ``instance-unreadable`` instead of a null here.
    _require(all(instance[key] is not None for key in ("boot_id", "pidns", "dir_token")))
    unreadable = _arr(value["unreadable"])
    _require(
        _int_in(value["uid"], 0, (1 << 32) - 1) and type(value["complete"]) is bool
        and all(_str_match(item, _HEX32) for item in unreadable)
        and unreadable == sorted(set(unreadable))
    )
    return Prepared(
        uid=value["uid"], instance=instance,
        hints=_unique_list(value["hints"], lambda item: _parse_hint(item, session_id)),
        claims=_unique_list(value["claims"], _parse_claim),
        unreadable=tuple(unreadable), complete=value["complete"],
    )


def parse_list(returncode: int, stdout: str | bytes, *, session_id: str) -> Listing:
    value = _reply(returncode, stdout, REGISTRATION_LIST)
    _require(set(value) == _LIST_KEYS)
    return Listing(
        instance=parse_instance(value["instance"]),
        hints=_unique_list(value["hints"], lambda item: _parse_hint(item, session_id)),
        claims=_unique_list(value["claims"], _parse_claim),
    )


def parse_fence(returncode: int, stdout: str | bytes) -> Fence:
    value = _reply(returncode, stdout, FENCE)
    _require(
        set(value) == {"contract", "version", "result", "instance"}
        and _str_in(value["result"], FENCE_RESULTS)
    )
    instance = None if value["instance"] is None else parse_instance(value["instance"])
    # ``fenced`` is decided after an instance check in the same process.
    _require(value["result"] != "fenced" or instance is not None)
    return Fence(result=value["result"], instance=instance)


def parse_identity(returncode: int, stdout: str | bytes) -> Identity:
    value = _reply(returncode, stdout, IDENTITY)
    _require(
        set(value) == {"contract", "version", "boot_id", "machine_id"}
        and (value["boot_id"] is None or _str_match(value["boot_id"], _UUID))
        and (value["machine_id"] == "" or _str_match(value["machine_id"], _HEX32))
    )
    return Identity(boot_id=value["boot_id"], machine_id=value["machine_id"])


# -- launch ---------------------------------------------------------------------


@dataclass(frozen=True)
class Ready:
    """The ready line of one launch: an untrusted hint until the handshake."""

    launch_id: str
    boot_id: str
    port: int
    host_pid: int
    host_start_ticks: int
    host_sid: int

    def expected_identity(self, host_generation: str | None = None) -> host_auth.HostIdentity:
        return expected_identity(
            port=self.port, host_pid=self.host_pid, host_start_ticks=self.host_start_ticks,
            boot_id=self.boot_id, host_generation=host_generation,
        )


@dataclass(frozen=True)
class LaunchFailure:
    """A launch without a ready line.

    ``code`` is the far side's value-free reason when its error line agrees
    with the exit code, else ``"unknown"``: the launch may then have started
    a Host, so its record stays ``launching``. A lone ``instance-mismatch`` or
    ``bad-secret`` reply sets ``before_fork``; ``fenced`` and ``busy`` do not.
    """

    code: str
    returncode: int
    before_fork: bool = False


def _parse_ready_line(line: str, launch_id: str, boot_id: str) -> Ready | None:
    try:
        value = strict_loads(line[len(READY_PREFIX):])
    except StrictJsonError:
        return None
    if not (isinstance(value, dict) and set(value) == _READY_KEYS):
        return None
    valid = (
        value["contract"] == READY and _int_in(value["version"], VERSION, VERSION)
        and value["launch_id"] == launch_id and value["boot_id"] == boot_id
        and _int_in(value["port"], 1, 65535) and _int_in(value["host_pid"], 2, MAX_PID)
        and _int_in(value["host_start_ticks"], 0, MAX_TICKS)
        and _int_in(value["host_sid"], 2, MAX_PID)
    )
    if not valid:
        return None
    return Ready(
        launch_id=launch_id, boot_id=boot_id, port=value["port"], host_pid=value["host_pid"],
        host_start_ticks=value["host_start_ticks"], host_sid=value["host_sid"],
    )


def _launch_error(line: str) -> str | None:
    try:
        value = strict_loads(line)
    except StrictJsonError:
        return None
    if (
        isinstance(value, dict) and set(value) == {"contract", "version", "error"}
        and value["contract"] == LAUNCH_ERROR and _int_in(value["version"], VERSION, VERSION)
        and _str_in(value["error"], LAUNCH_ERRORS)
    ):
        return str(value["error"])
    return None


def parse_launch(
    returncode: int, stdout: str | bytes, *, launch_id: str, boot_id: str,
) -> Ready | LaunchFailure:
    """The outcome of ``--launch-v2`` (design section 6.1, step 7).

    The last line starting with ``CDH-READY `` is the ready line, so a shell
    startup file that prints cannot mislead the bridge. A ready line for this
    launch id and boot id wins over the exit code: the handshake, not the
    line, decides whether the Host is live.
    """
    line = _last_line(stdout, lambda text: text.startswith(READY_PREFIX))
    if line is not None and _within(line, MAX_LINE_BYTES):
        ready = _parse_ready_line(line, launch_id, boot_id)
        if ready is not None:
            return ready
    line = _last_line(
        stdout, lambda text: _within(text, MAX_LINE_BYTES) and _launch_error(text) is not None,
    )
    code = _launch_error(line) if line is not None else None
    if code is None or returncode != _LAUNCH_EXIT.get(code, _ERROR_EXIT):
        return LaunchFailure(code="unknown", returncode=returncode)
    before_fork = code in {"instance-mismatch", "bad-secret"} and line is not None and (
        stdout.strip() == (line.encode("utf-8") if isinstance(stdout, bytes) else line)
    )
    return LaunchFailure(code=code, returncode=returncode, before_fork=before_fork)


# -- command builders -----------------------------------------------------------


def _bundle_command(bundle: str, args: Sequence[str]) -> str:
    _require(bool(bundle), "bad-arguments")
    return " ".join(shlex.quote(part) for part in ("python3", "-I", "-S", bundle, *args))


def _session(session_id: str) -> str:
    _require(_str_match(session_id, _SID), "bad-arguments")
    return session_id


def _recorded_args(instance: Mapping[str, object]) -> list[str]:
    init_start = instance.get("init_start")
    _require(
        _str_match(instance.get("boot_id"), _UUID) and _str_match(instance.get("pidns"), _PIDNS)
        and _str_match(instance.get("dir_token"), _HEX32)
        and (init_start is None or _int_in(init_start, 0, MAX_TICKS)),
        "bad-arguments",
    )
    return [
        f"--boot-id={instance['boot_id']}", f"--pidns={instance['pidns']}",
        f"--dir-token={instance['dir_token']}",
        f"--init-start={'none' if init_start is None else init_start}",
    ]


def prepare_command(bundle: str, session_id: str) -> str:
    return _bundle_command(bundle, ["--prepare-launch", f"--session={_session(session_id)}"])


def list_command(bundle: str, session_id: str, *, require_complete: bool = False) -> str:
    args = ["--list-registrations", f"--session={_session(session_id)}"]
    if require_complete:
        args.append("--require-complete")
    return _bundle_command(bundle, args)


def identity_command(bundle: str) -> str:
    return _bundle_command(bundle, ["--identity"])


def fence_command(
    bundle: str, session_id: str, launch_id: str, token: str,
    instance: Mapping[str, object],
) -> str:
    _require(_str_match(launch_id, _HEX32) and _str_match(token, _HEX32), "bad-arguments")
    return _bundle_command(bundle, [
        "--fence-launch", f"--session={_session(session_id)}",
        f"--launch-id={launch_id}", f"--token={token}", *_recorded_args(instance),
    ])


def launch_command(
    bundle: str, session_id: str, launch_id: str, instance: Mapping[str, object],
    child_argv: Sequence[str], *, cwd: str | None = None,
    policy_context: str | None = None,
) -> str:
    """``--launch-v2`` for the recorded instance; the secret goes on stdin only."""
    _require(_str_match(launch_id, _HEX32), "bad-arguments")
    _require(bool(child_argv) and all(isinstance(arg, str) for arg in child_argv),
             "bad-arguments")
    options = [
        "--launch-v2", f"--session={_session(session_id)}", f"--launch-id={launch_id}",
        *_recorded_args(instance),
    ]
    if cwd is not None:
        options.append(f"--cwd={cwd}")
    if policy_context is not None:
        options.append(f"--repository-policy-context={policy_context}")
    return _bundle_command(bundle, [*options, "--", *child_argv])


def launch_input(secret_hex: str) -> bytes:
    """The launch's stdin: exactly the secret and one newline."""
    _require(_str_match(secret_hex, _HEX64), "bad-secret")
    return (secret_hex + "\n").encode("ascii")
