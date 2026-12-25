"""Far-side v2 bridge contracts: strict reply parsers and command builders."""

from __future__ import annotations

import json
import shlex
from typing import Any

import pytest

from agent_bridge.session_host import far_side_v2 as fs

pytestmark = [pytest.mark.portfolio_tier("T0")]

_SID = "sid-1"
_LAUNCH = "0123456789abcdef0123456789abcdef"
_OTHER = "fedcba9876543210fedcba9876543210"
_BOOT = "00000000-0000-4000-8000-000000000001"
_PIDNS = "pid:[4026532001]"
_TOKEN = "a" * 32
_SECRET = "5e" * 32
_DROP = object()


def _line(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _with(value: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    out = dict(value)
    for key, change in changes.items():
        if change is _DROP:
            out.pop(key, None)
        else:
            out[key] = change
    return out


def _instance(**changes: Any) -> dict[str, Any]:
    return _with({
        "boot_id": _BOOT, "pidns": _PIDNS, "init_start": 17,
        "dir_token": "b" * 32, "machine_id": "c" * 32,
    }, changes)


def _hint(**changes: Any) -> dict[str, Any]:
    return _with({
        "contract": fs.REGISTRATION, "version": 2, "session_id": _SID,
        "launch_id": _LAUNCH, "port": 40000, "host_pid": 4242,
        "host_start_ticks": 123456, "host_sid": 4242, "boot_id": _BOOT,
    }, changes)


def _host_claim(**changes: Any) -> dict[str, Any]:
    return _with({
        "kind": "host", "host_pid": 4242, "host_start_ticks": 123456, "host_sid": 4242,
        "boot_id": _BOOT, "pidns": _PIDNS, "init_start": 17,
    }, changes)


def _prepare(**changes: Any) -> dict[str, Any]:
    return _with({
        "contract": fs.PREPARE, "version": 2, "uid": 1000, "instance": _instance(),
        "hints": [_hint()], "claims": [{"launch_id": _LAUNCH, "body": _host_claim()}],
        "unreadable": [], "complete": True,
    }, changes)


def _ready(**changes: Any) -> str:
    return fs.READY_PREFIX + _line(_with({
        "contract": fs.READY, "version": 2, "launch_id": _LAUNCH, "boot_id": _BOOT,
        "port": 40000, "host_pid": 4242, "host_start_ticks": 123456, "host_sid": 4242,
    }, changes))


def _launch_error(code: str) -> str:
    return _line({"contract": fs.LAUNCH_ERROR, "version": 2, "error": code})


def _code(call: Any) -> str:
    with pytest.raises(fs.FarSideError) as caught:
        call()
    return caught.value.code


# -- registration replies -------------------------------------------------------


@pytest.mark.parametrize("stdout", [
    _line(_prepare()),
    "Welcome to the far side\n\n" + _line(_prepare()) + "\n\n",
    ("motd\n" + _line(_prepare()) + "\n").encode(),
])
def test_prepare_reads_the_last_line_after_startup_noise(stdout: str | bytes) -> None:
    prepared = fs.parse_prepare(0, stdout, session_id=_SID)
    assert prepared.uid == 1000 and prepared.complete is True
    assert prepared.instance == _instance()
    assert prepared.hints == (_hint(),)
    assert prepared.claims == ({"launch_id": _LAUNCH, "body": _host_claim()},)


def test_prepare_accepts_an_unreadable_init_start_and_a_fence_claim() -> None:
    prepared = fs.parse_prepare(0, _line(_prepare(
        instance=_instance(init_start=None, machine_id=""),
        claims=[{"launch_id": _LAUNCH, "body": {"kind": "fence", "token": _TOKEN}},
                {"launch_id": _OTHER, "body": _host_claim(init_start=None)}],
        unreadable=[_LAUNCH, _OTHER], complete=False,
    )), session_id=_SID)
    assert prepared.instance["init_start"] is None and prepared.unreadable == (_LAUNCH, _OTHER)
    assert [fs._obj(claim["body"])["kind"] for claim in prepared.claims] == ["fence", "host"]


@pytest.mark.parametrize("changes", [
    {"extra": 1},
    {"complete": _DROP},
    {"version": True},
    {"version": 1},
    {"contract": fs.REGISTRATION_LIST},
    {"uid": True},
    {"uid": -1},
    {"complete": 1},
    {"instance": _instance(boot_id=None)},
    {"instance": _instance(pidns=None)},
    {"instance": _instance(dir_token=None)},
    {"instance": _instance(extra=1)},
    {"instance": _instance(machine_id=_DROP)},
    {"instance": _instance(init_start=True)},
    {"instance": _instance(boot_id="0000000A-0000-4000-8000-000000000001")},
    {"unreadable": [_OTHER, _LAUNCH]},
    {"unreadable": [_LAUNCH, _LAUNCH]},
    {"unreadable": ["x"]},
    {"hints": [_hint(session_id="sid-2")]},
    {"hints": [_hint(), _hint()]},
    {"hints": [_hint(host_pid=True)]},
    {"hints": [_hint(host_pid=1)]},
    {"hints": [_hint(port=0)]},
    {"hints": [_hint(port=65536)]},
    {"hints": [_hint(launch_id=_LAUNCH.upper())]},
    {"hints": [_hint(extra=1)]},
    {"hints": {}},
    {"claims": [{"launch_id": _LAUNCH, "body": _host_claim()}] * 2},
    {"claims": [{"launch_id": _LAUNCH, "body": {"kind": "fence", "token": _TOKEN, "x": 1}}]},
    {"claims": [{"launch_id": _LAUNCH, "body": {"kind": "other"}}]},
    {"claims": [{"launch_id": _LAUNCH, "body": _host_claim(pidns="4026532001")}]},
    {"claims": [{"launch_id": _LAUNCH, "body": _host_claim(host_sid=1)}]},
    {"claims": [{"launch_id": "x", "body": {"kind": "fence", "token": _TOKEN}}]},
])
def test_prepare_refuses_any_malformed_reply(changes: dict[str, Any]) -> None:
    stdout = _line(_prepare(**changes))
    assert _code(lambda: fs.parse_prepare(0, stdout, session_id=_SID)) == "bad-reply"


@pytest.mark.parametrize("stdout", [
    '{"contract":"x","contract":"y"}',
    '{"contract":"copilot-driver.host-prepare","version":NaN}',
    "[" * 10000 + "]" * 10000,
    "not json",
    '"a string"',
    "x" * (fs.MAX_REPLY_BYTES + 1),
])
def test_replies_refuse_non_strict_or_oversized_json(stdout: str) -> None:
    assert _code(lambda: fs.parse_prepare(0, stdout, session_id=_SID)) == "bad-reply"


@pytest.mark.parametrize(
    "stdout", ["", " \n\n", b"\xff\n", _line(_prepare()).encode() + b"\n\xfe"],
)
def test_replies_without_a_readable_line_are_no_reply(stdout: str | bytes) -> None:
    assert _code(lambda: fs.parse_prepare(0, stdout, session_id=_SID)) == "no-reply"


@pytest.mark.parametrize("returncode", [1, 2, -9])
def test_a_reply_needs_a_zero_exit(returncode: int) -> None:
    stdout = _line(_prepare())
    assert _code(lambda: fs.parse_prepare(returncode, stdout, session_id=_SID)) == "bad-reply"


@pytest.mark.parametrize("code", sorted(fs.REGISTRATION_ERRORS))
def test_a_registration_error_is_a_refusal_with_its_code(code: str) -> None:
    stdout = _line({"contract": fs.REGISTRATION_ERROR, "version": 2, "error": code})
    with pytest.raises(fs.FarSideRefusal) as caught:
        fs.parse_list(2, stdout, session_id=_SID)
    assert caught.value.code == code


@pytest.mark.parametrize(("returncode", "value"), [
    (2, {"contract": fs.REGISTRATION_ERROR, "version": 2, "error": "not-a-code"}),
    (0, {"contract": fs.REGISTRATION_ERROR, "version": 2, "error": "bad-session"}),
    (2, {"contract": fs.REGISTRATION_ERROR, "version": 2, "error": "bad-session", "x": 1}),
    (2, {"contract": fs.REGISTRATION_ERROR, "version": 1, "error": "bad-session"}),
    (2, {"contract": fs.REGISTRATION_ERROR, "version": 2, "error": ["bad-session"]}),
    (2, {"contract": fs.REGISTRATION_ERROR, "version": 2, "error": {"code": "bad-session"}}),
    (2, {"contract": fs.REGISTRATION_ERROR, "version": 2, "error": None}),
])
def test_an_unrecognised_refusal_is_a_bad_reply(returncode: int, value: dict[str, Any]) -> None:
    with pytest.raises(fs.FarSideError) as caught:
        fs.parse_list(returncode, _line(value), session_id=_SID)
    assert type(caught.value) is fs.FarSideError and caught.value.code == "bad-reply"


def test_failures_never_carry_the_rejected_values() -> None:
    secret_sid = "sid-" + _SECRET[:16]
    stdout = _line(_prepare(hints=[_hint(session_id=secret_sid)]))
    with pytest.raises(fs.FarSideError) as caught:
        fs.parse_prepare(0, stdout, session_id=_SID)
    assert caught.value.args == ("bad-reply",) and secret_sid not in repr(caught.value)
    assert caught.value.__suppress_context__ or caught.value.__context__ is None


def _listing(**changes: Any) -> dict[str, Any]:
    return _with({
        "contract": fs.REGISTRATION_LIST, "version": 2, "instance": _instance(),
        "hints": [_hint()], "claims": [],
    }, changes)


def test_a_listing_of_an_absent_session_dir_has_no_dir_token() -> None:
    listing = fs.parse_list(0, _line(_listing(
        instance=_instance(dir_token=None), hints=[],
    )), session_id=_SID)
    assert listing.instance["dir_token"] is None and listing.hints == listing.claims == ()


@pytest.mark.parametrize("changes", [
    {"hints": [_hint(), _hint()]},
    {"hints": [_hint(session_id="sid-2")]},
    {"instance": _instance(dir_token=_DROP)},
    {"unreadable": []},
    {"contract": fs.PREPARE},
])
def test_a_malformed_listing_is_refused(changes: dict[str, Any]) -> None:
    stdout = _line(_listing(**changes))
    assert _code(lambda: fs.parse_list(0, stdout, session_id=_SID)) == "bad-reply"


@pytest.mark.parametrize(("result", "instance", "ok"), [
    ("fenced", _instance(), True),
    ("claimed", _instance(), True),
    ("unknown", _instance(), True),
    ("unknown", None, True),
    ("claimed", None, True),
    ("fenced", None, False),
    ("maybe", _instance(), False),
    (["fenced"], _instance(), False),
    ({"result": "fenced"}, _instance(), False),
])
def test_fence_results(result: Any, instance: dict[str, Any] | None, ok: bool) -> None:
    stdout = _line({"contract": fs.FENCE, "version": 2, "result": result, "instance": instance})
    if ok:
        assert fs.parse_fence(0, stdout) == fs.Fence(result=result, instance=instance)
    else:
        assert _code(lambda: fs.parse_fence(0, stdout)) == "bad-reply"


@pytest.mark.parametrize(("boot", "machine", "ok"), [
    (_BOOT, "c" * 32, True), (None, "", True), (_BOOT, "C" * 32, False),
    ("x", "", False), (_BOOT, None, False),
])
def test_identity_replies(boot: str | None, machine: str | None, ok: bool) -> None:
    stdout = _line({"contract": fs.IDENTITY, "version": 2, "boot_id": boot, "machine_id": machine})
    if ok:
        assert fs.parse_identity(0, stdout) == fs.Identity(boot_id=boot, machine_id=str(machine))
    else:
        assert _code(lambda: fs.parse_identity(0, stdout)) == "bad-reply"


# -- launch outcome -------------------------------------------------------------


def _launch(returncode: int, stdout: str | bytes) -> fs.Ready | fs.LaunchFailure:
    return fs.parse_launch(returncode, stdout, launch_id=_LAUNCH, boot_id=_BOOT)


@pytest.mark.parametrize("returncode", [0, 1, 255])
def test_a_ready_line_for_this_launch_wins_over_the_exit_code(returncode: int) -> None:
    ready = _launch(returncode, "motd\n" + _ready() + "\n")
    assert ready == fs.Ready(
        launch_id=_LAUNCH, boot_id=_BOOT, port=40000, host_pid=4242,
        host_start_ticks=123456, host_sid=4242,
    )
    assert isinstance(ready, fs.Ready)
    identity = ready.expected_identity()
    assert (identity.port, identity.host_pid, identity.host_start_ticks, identity.boot_id) == (
        40000, 4242, "123456", _BOOT)


@pytest.mark.parametrize("stdout", [
    _ready(launch_id=_OTHER),
    _ready(boot_id="00000000-0000-4000-8000-000000000002"),
    _ready(port=True),
    _ready(host_sid=1),
    _ready(extra=1),
    _ready(version=3),
    _ready() + " " * fs.MAX_LINE_BYTES,
    # The last ready line decides: an earlier valid one is not used.
    _ready() + "\n" + _ready(launch_id=_OTHER),
    "",
    b"\xff" + _ready().encode(),
])
def test_launch_without_a_valid_last_ready_line_is_unknown(stdout: str | bytes) -> None:
    assert _launch(0, stdout) == fs.LaunchFailure(code="unknown", returncode=0)


def test_only_the_last_ready_line_is_read() -> None:
    assert isinstance(_launch(0, _ready(launch_id=_OTHER) + "\n" + _ready()), fs.Ready)


@pytest.mark.parametrize(("code", "returncode", "expected"), [
    ("fenced", 3, "fenced"),
    ("busy", 4, "busy"),
    ("bad-secret", 2, "bad-secret"),
    ("no-subreaper", 2, "no-subreaper"),
    ("io-error", 2, "io-error"),
    ("fenced", 2, "unknown"),
    ("busy", 2, "unknown"),
    ("bad-secret", 3, "unknown"),
    ("host-failed", 0, "unknown"),
    ("not-a-code", 2, "unknown"),
])
def test_a_launch_error_counts_only_when_the_exit_code_agrees(
    code: str, returncode: int, expected: str,
) -> None:
    stdout = "motd\n" + _launch_error(code) + "\ntrailing noise\n"
    assert _launch(returncode, stdout) == fs.LaunchFailure(code=expected, returncode=returncode)


@pytest.mark.parametrize("code", [["fenced"], {"error": "fenced"}, None, 3])
def test_a_launch_error_of_the_wrong_type_is_unknown(code: object) -> None:
    stdout = _line({"contract": fs.LAUNCH_ERROR, "version": 2, "error": code})
    assert _launch(3, stdout) == fs.LaunchFailure(code="unknown", returncode=3)


def test_an_oversized_launch_error_line_is_unknown() -> None:
    stdout = _launch_error("fenced") + " " * fs.MAX_LINE_BYTES
    assert _launch(3, stdout) == fs.LaunchFailure(code="unknown", returncode=3)


# -- auth and identity ----------------------------------------------------------


def test_generated_identifiers_are_fresh_and_well_formed() -> None:
    ids = {fs.new_launch_id() for _ in range(8)} | {fs.new_fence_token() for _ in range(8)}
    assert len(ids) == 16 and all(fs._HEX32.fullmatch(item) for item in ids)
    secret = fs.new_launch_secret()
    assert fs._HEX64.fullmatch(secret) and secret != fs.new_launch_secret()


def test_make_auth_binds_the_secret_without_exposing_it() -> None:
    auth = fs.make_auth(_SECRET, _SID, _LAUNCH)
    assert auth.key == bytes.fromhex(_SECRET) and (auth.sid, auth.launch_id) == (_SID, _LAUNCH)
    assert _SECRET not in repr(auth) and repr(auth.key) not in repr(auth)


@pytest.mark.parametrize(("secret", "sid", "launch", "code"), [
    (_SECRET.upper(), _SID, _LAUNCH, "bad-secret"),
    (_SECRET[:-2], _SID, _LAUNCH, "bad-secret"),
    (_SECRET + "\n", _SID, _LAUNCH, "bad-secret"),
    (_SECRET, "a/b", _LAUNCH, "bad-arguments"),
    (_SECRET, _SID, _LAUNCH.upper(), "bad-arguments"),
])
def test_make_auth_refuses_bad_arguments(secret: str, sid: str, launch: str, code: str) -> None:
    with pytest.raises(fs.FarSideError) as caught:
        fs.make_auth(secret, sid, launch)
    assert caught.value.code == code and secret not in str(caught.value)


@pytest.mark.parametrize("changes", [
    {"port": 0}, {"port": True}, {"host_pid": 1}, {"host_start_ticks": -1},
    {"host_start_ticks": "1"}, {"boot_id": ""}, {"host_generation": "x"},
])
def test_expected_identity_refuses_out_of_range_values(changes: dict[str, Any]) -> None:
    values: dict[str, Any] = {
        "port": 40000, "host_pid": 4242, "host_start_ticks": 1, "boot_id": _BOOT,
    }
    values.update(changes)
    assert _code(lambda: fs.expected_identity(**values)) == "bad-arguments"


@pytest.mark.parametrize(("support", "ok"), [
    ({"host_auth": [1, 2], "registration": 2}, True),
    ({"host_auth": [1], "registration": 2}, False),
    ({"host_auth": [2], "registration": 1}, False),
    ({"host_auth": [2], "registration": True}, False),
    ({"host_auth": [True, 2.0], "registration": 2}, False),
    ({"registration": 2}, False),
    ([2], False),
])
def test_supports_v2(support: object, ok: bool) -> None:
    assert fs.supports_v2(support) is ok


# -- instance rules -------------------------------------------------------------


@pytest.mark.parametrize(("current", "recorded", "same"), [
    (_instance(), _instance(), True),
    (_instance(machine_id=""), _instance(), True),
    (_instance(init_start=None), _instance(init_start=None), True),
    (_instance(init_start=None), _instance(), False),
    (_instance(), _instance(init_start=18), False),
    (_instance(dir_token=None), _instance(dir_token=None), False),
    (_instance(boot_id="00000000-0000-4000-8000-000000000002"), _instance(), False),
    (_instance(pidns="pid:[1]"), _instance(), False),
    (_instance(init_start=True), _instance(init_start=True), False),
])
def test_same_instance(current: dict[str, Any], recorded: dict[str, Any], same: bool) -> None:
    assert fs.same_instance(current, recorded) is same


@pytest.mark.parametrize(("instance", "private", "scope"), [
    (_instance(), True, "start"),
    (_instance(), False, "weak"),
    (_instance(pidns=fs.INITIAL_PIDNS), True, "weak"),
    (_instance(init_start=None), True, "weak"),
])
def test_instance_scope(instance: dict[str, Any], private: bool, scope: str) -> None:
    assert fs.instance_scope(instance, private_pid_mode=private) == scope


# -- command builders -----------------------------------------------------------


def test_registration_commands_are_quoted_bundle_invocations() -> None:
    bundle = "/home/u/.cache/agent bridge/host.pyz"
    assert shlex.split(fs.prepare_command(bundle, _SID)) == [
        "python3", "-I", "-S", bundle, "--prepare-launch", f"--session={_SID}"]
    assert shlex.split(fs.list_command(bundle, _SID))[4:] == [
        "--list-registrations", f"--session={_SID}"]
    assert shlex.split(fs.identity_command(bundle))[4:] == ["--identity"]
    assert shlex.split(fs.fence_command(
        bundle, _SID, _LAUNCH, _TOKEN, _instance(init_start=None),
    ))[4:] == [
        "--fence-launch", f"--session={_SID}", f"--launch-id={_LAUNCH}", f"--token={_TOKEN}",
        f"--boot-id={_BOOT}", f"--pidns={_PIDNS}", f"--dir-token={'b' * 32}",
        "--init-start=none",
    ]


def test_launch_command_keeps_child_arguments_literal_and_the_secret_off_argv() -> None:
    cwd = "/w/$(touch pwned) dir"
    command = fs.launch_command(
        "/b/host.pyz", _SID, _LAUNCH, _instance(), ["copilot", "--acp", "a b", "--", "'"],
        cwd=cwd, policy_context="ctx;x",
    )
    assert shlex.split(command)[4:] == [
        "--launch-v2", f"--session={_SID}", f"--launch-id={_LAUNCH}", f"--boot-id={_BOOT}",
        f"--pidns={_PIDNS}", f"--dir-token={'b' * 32}", "--init-start=17", f"--cwd={cwd}",
        "--repository-policy-context=ctx;x", "--", "copilot", "--acp", "a b", "--", "'",
    ]
    assert fs.launch_input(_SECRET) == (_SECRET + "\n").encode()
    assert _SECRET not in command


@pytest.mark.parametrize("build", [
    lambda: fs.prepare_command("", _SID),
    lambda: fs.prepare_command("/b", "a/b"),
    lambda: fs.list_command("/b", ""),
    lambda: fs.fence_command("/b", _SID, _LAUNCH, "x", _instance()),
    lambda: fs.fence_command("/b", _SID, "x", _TOKEN, _instance()),
    lambda: fs.fence_command("/b", _SID, _LAUNCH, _TOKEN, _instance(dir_token=None)),
    lambda: fs.fence_command("/b", _SID, _LAUNCH, _TOKEN, _instance(init_start=True)),
    lambda: fs.launch_command("/b", _SID, _LAUNCH, _instance(), []),
    lambda: fs.launch_command("/b", _SID, _LAUNCH, _instance(pidns=None), ["copilot"]),
    lambda: fs.launch_command("/b", _SID, _LAUNCH.upper(), _instance(), ["copilot"]),
])
def test_builders_refuse_bad_arguments(build: Any) -> None:
    assert _code(build) == "bad-arguments"


@pytest.mark.parametrize("secret", ["", _SECRET.upper(), _SECRET[:-1], _SECRET + "\n"])
def test_launch_input_refuses_a_malformed_secret(secret: str) -> None:
    assert _code(lambda: fs.launch_input(secret)) == "bad-secret"
