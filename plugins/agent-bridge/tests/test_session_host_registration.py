"""Far-side v2 registration: session dir, instance, claims, hints and strict JSON."""

from __future__ import annotations

import errno
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any

import pytest

pytestmark = [
    pytest.mark.portfolio_tier("T2"),
    pytest.mark.effect("filesystem"),
    pytest.mark.effect("process"),
    pytest.mark.contract("agent_remote_driver.session_host.registration"),
]

if sys.platform != "linux":
    pytest.skip("the v2 far side is Linux-only", allow_module_level=True)

from agent_remote_driver.session_host import host_registration as reg
from agent_remote_driver.session_host import launcher
from agent_remote_driver.session_host.strict_json import StrictJsonError, strict_loads

_SID = "sid-1"
_LAUNCH = "0123456789abcdef0123456789abcdef"
_OTHER = "fedcba9876543210fedcba9876543210"
_TOKEN = "a" * 32
_BOOT = "00000000-0000-4000-8000-000000000001"
Cap = pytest.CaptureFixture[str]


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    path.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(path))
    return path


def _session(home: Path, sid: str = _SID) -> Path:
    return home / ".agent-bridge" / "session-hosts" / "v2" / sid


def _files(home: Path) -> dict[str, bytes]:
    root = home / ".agent-bridge"
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*")) if path.is_file() and not path.is_symlink()
    } if root.exists() else {}


def _cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    status = reg.main(argv)
    out = capsys.readouterr().out
    assert out.endswith("\n") and out.count("\n") == 1
    return status, json.loads(out)


def _hint(**changes: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "contract": reg.REGISTRATION, "version": 2, "session_id": _SID,
        "launch_id": _LAUNCH, "port": 40000, "host_pid": 4242,
        "host_start_ticks": 123456, "host_sid": 4242, "boot_id": _BOOT,
    }
    value.update(changes)
    return value


def _recorded(prepared: dict[str, Any], **changes: Any) -> dict[str, Any]:
    instance = prepared["instance"]
    value = {key: instance[key] for key in ("boot_id", "pidns", "init_start", "dir_token")}
    value.update(changes)
    return value


def _fence_argv(recorded: dict[str, Any], token: str = _TOKEN) -> list[str]:
    init = recorded["init_start"]
    return [
        "--fence-launch", "--session", _SID, "--launch-id", _LAUNCH, "--token", token,
        "--boot-id", recorded["boot_id"], "--pidns", recorded["pidns"],
        "--dir-token", recorded["dir_token"],
        "--init-start", "none" if init is None else str(init),
    ]


def test_prepare_creates_a_private_session_dir_once(home: Path, capsys: Cap) -> None:
    status, first = _cli(["--prepare-launch", "--session", _SID], capsys)
    assert status == 0 and first["contract"] == reg.PREPARE
    assert first["uid"] == os.geteuid() and first["hints"] == [] and first["claims"] == []
    session = _session(home)
    for path in (session, session.parent):
        assert path.stat().st_mode & 0o777 == 0o700
    token = (session / reg.DIR_TOKEN).read_text()
    assert first["instance"]["dir_token"] == token and len(token) == 32
    assert (session / reg.DIR_TOKEN).stat().st_mode & 0o777 == 0o600
    _, second = _cli(["--prepare-launch", "--session", _SID], capsys)
    assert second["instance"] == first["instance"]
    assert sorted(os.listdir(session)) == [reg.DIR_TOKEN]


def test_shared_ancestors_may_be_group_readable_but_v2_must_be_private(
    home: Path,
    capsys: Cap,
) -> None:
    (home / ".agent-bridge" / "session-hosts").mkdir(parents=True)
    (home / ".agent-bridge").chmod(0o755)
    (home / ".agent-bridge" / "session-hosts").chmod(0o775)
    assert _cli(["--prepare-launch", "--session", _SID], capsys)[0] == 0
    (home / ".agent-bridge" / "session-hosts" / "v2").chmod(0o750)
    assert _cli(["--prepare-launch", "--session", _SID], capsys) == (
        2, {"contract": reg.ERROR, "version": 2, "error": "unsafe-directory"},
    )


@pytest.mark.parametrize("case", ["world-writable", "symlink", "session-mode", "file"])
def test_unsafe_directories_fail_closed(
    home: Path,
    tmp_path: Path,
    capsys: Cap,
    case: str,
) -> None:
    root = home / ".agent-bridge"
    if case == "world-writable":
        root.mkdir()
        root.chmod(0o777)
    elif case == "symlink":
        (tmp_path / "elsewhere").mkdir(mode=0o700)
        root.symlink_to(tmp_path / "elsewhere")
    elif case == "session-mode":
        _session(home).mkdir(parents=True)
        _session(home).chmod(0o750)
    else:
        root.write_text("")
    before = _files(home)
    for command in ("--prepare-launch", "--list-registrations"):
        status, reply = _cli([command, "--session", _SID], capsys)
        assert (status, reply["error"]) == (2, "unsafe-directory")
    assert _files(home) == before
    assert not (tmp_path / "elsewhere" / "session-hosts").exists()


def test_a_malformed_dir_token_is_unreadable_not_replaced(home: Path, capsys: Cap) -> None:
    _cli(["--prepare-launch", "--session", _SID], capsys)
    (_session(home) / reg.DIR_TOKEN).write_text("not-a-token")
    status, reply = _cli(["--prepare-launch", "--session", _SID], capsys)
    assert (status, reply["error"]) == (2, "instance-unreadable")
    assert (_session(home) / reg.DIR_TOKEN).read_text() == "not-a-token"
    status, reply = _cli(["--list-registrations", "--session", _SID, "--require-complete"], capsys)
    assert (status, reply["error"]) == (2, "instance-unreadable")
    assert (_session(home) / reg.DIR_TOKEN).read_text() == "not-a-token"


def test_strict_list_refuses_a_directory_without_its_token(home: Path, capsys: Cap) -> None:
    _cli(["--prepare-launch", "--session", _SID], capsys)
    (_session(home) / reg.DIR_TOKEN).unlink()
    status, reply = _cli(["--list-registrations", "--session", _SID, "--require-complete"], capsys)
    assert (status, reply["error"]) == (2, "instance-unreadable")
    assert not (_session(home) / reg.DIR_TOKEN).exists()


@pytest.mark.parametrize("options", [[], ["--require-complete"]])
def test_list_on_an_absent_session_creates_nothing(home: Path, capsys: Cap, options: list[str]) -> None:
    status, reply = _cli(["--list-registrations", "--session", _SID, *options], capsys)
    assert status == 0 and reply["contract"] == reg.REGISTRATION_LIST
    assert reply["hints"] == [] and reply["claims"] == []
    assert reply["instance"]["dir_token"] is None
    assert not (home / ".agent-bridge").exists()


def _write_raw(home: Path, name: str, data: bytes) -> None:
    (_session(home) / name).write_bytes(data)


def test_list_skips_what_prepare_reports_as_unreadable(
    home: Path,
    capsys: Cap,
    tmp_path: Path,
) -> None:
    _cli(["--prepare-launch", "--session", _SID], capsys)
    session = _session(home)
    with reg.session_dir(_SID, create=False) as dirfd:
        assert dirfd is not None
        reg.write_registration(
            dirfd, session_id=_SID, launch_id=_LAUNCH, port=40000, host_pid=4242,
            host_start_ticks=123456, host_sid=4242, boot_id=_BOOT,
        )
        assert reg.create_claim(dirfd, _LAUNCH, {"kind": "fence", "token": _TOKEN})
    skipped = {
        "1" * 32: b'{"port": 1, ' + json.dumps(_hint(launch_id="1" * 32))[1:].encode(),
        "2" * 32: json.dumps(_hint(launch_id="2" * 32, port=True)).encode(),
        "3" * 32: json.dumps(_hint(launch_id="3" * 32, host_pid=1.5)).encode(),
        "4" * 32: json.dumps(_hint(launch_id="4" * 32, session_id="sid-2")).encode(),
        "5" * 32: json.dumps(_hint(launch_id=_LAUNCH)).encode(),
        "6" * 32: json.dumps(_hint(launch_id="6" * 32, extra=1)).encode(),
        "7" * 32: json.dumps(_hint(launch_id="7" * 32, port=70000)).encode(),
        "8" * 32: b'{"x": NaN}',
        "9" * 32: b" " * (reg.MAX_ENTRY_BYTES + 1),
    }
    for stem, data in skipped.items():
        _write_raw(home, f"{stem}.json", data)
    (tmp_path / "target.json").write_text(json.dumps(_hint(launch_id="b" * 32)))
    (session / ("b" * 32 + ".json")).symlink_to(tmp_path / "target.json")
    os.mkfifo(session / ("c" * 32 + ".json"))
    _write_raw(home, "d" * 32 + ".claim", b"{broken")
    _write_raw(home, "e" * 32 + ".claim", b'{"kind": "fence", "token": "x"}')
    (session / ("f" * 32 + ".claim")).mkdir()
    _write_raw(home, f"{reg.TEMP_PREFIX}{_OTHER}-{'0' * 16}", b"{}")
    _write_raw(home, f"{reg.TEMP_PREFIX}{reg.DIR_TOKEN}-{'1' * 16}", b"")
    _write_raw(home, reg.HOST_LOCK, b"")
    before = _files(home)
    status, listed = _cli(["--list-registrations", "--session", _SID], capsys)
    assert status == 0 and set(listed) == {"contract", "version", "instance", "hints", "claims"}
    assert listed["hints"] == [_hint()]
    assert listed["claims"] == [{"launch_id": _LAUNCH, "body": {"kind": "fence", "token": _TOKEN}}]
    status, refused = _cli(["--list-registrations", "--session", _SID, "--require-complete"], capsys)
    assert (status, refused["error"]) == (2, "bad-registration")
    status, prepared = _cli(["--prepare-launch", "--session", _SID], capsys)
    assert status == 0 and prepared["complete"] is True
    assert (prepared["hints"], prepared["claims"]) == (listed["hints"], listed["claims"])
    unreadable = [*skipped, *(stem * 32 for stem in "bcdef")]
    assert prepared["unreadable"] == sorted(unreadable)
    assert _files(home) == before


@pytest.mark.parametrize("difference", ["missing", "spent", "boot_id", "host_pid", "host_start_ticks", "host_sid", "none"])
def test_strict_list_requires_a_matching_published_host_identity(home: Path, capsys: Cap, difference: str) -> None:
    _, prepared = _cli(["--prepare-launch", "--session", _SID], capsys)
    instance = prepared["instance"]
    pid = os.getpid()
    ticks = int(Path(f"/proc/{pid}/stat").read_bytes().rpartition(b")")[2].split()[19])
    identity = {
        "host_pid": pid, "host_start_ticks": ticks + int(difference == "spent"), "host_sid": pid,
        "boot_id": instance["boot_id"],
    }
    with reg.session_dir(_SID, create=False) as dirfd:
        assert dirfd is not None
        assert reg.create_claim(dirfd, _LAUNCH, {
            "kind": "host", **identity, "pidns": instance["pidns"], "init_start": instance["init_start"],
        })
        if difference not in ("missing", "spent"):
            changed = dict(identity)
            if difference == "boot_id":
                changed[difference] = _BOOT if instance["boot_id"] != _BOOT else "10000000-0000-4000-8000-000000000001"
            elif difference != "none":
                changed[difference] = changed[difference] + 1
            reg.write_registration(dirfd, session_id=_SID, launch_id=_LAUNCH, port=40000, **changed)
    argv = ["--list-registrations", "--session", _SID]
    status, permissive = _cli(argv, capsys)
    assert status == 0 and bool(permissive["hints"]) == (difference not in ("missing", "spent")) and permissive["claims"]
    status, strict = _cli([*argv, "--require-complete"], capsys)
    if difference == "none":
        assert status == 0 and strict == permissive
    else:
        assert (status, strict["error"]) == (2, "bad-registration")


@pytest.mark.parametrize("name", [
    "README", "dir-token.bak", ".tmp-x", f"{_LAUNCH}.json.bak", f"{_LAUNCH.upper()}.claim",
    f"{reg.TEMP_PREFIX}{_LAUNCH}-{'0' * 15}", f"{_LAUNCH}.lock",
])
def test_prepare_reports_an_unrecognised_name_as_incomplete(
    home: Path,
    capsys: Cap,
    name: str,
) -> None:
    _cli(["--prepare-launch", "--session", _SID], capsys)
    _write_raw(home, name, b"{}")
    _, prepared = _cli(["--prepare-launch", "--session", _SID], capsys)
    assert (prepared["complete"], prepared["unreadable"]) == (False, [])
    status, listed = _cli(["--list-registrations", "--session", _SID], capsys)
    assert status == 0 and (listed["hints"], listed["claims"]) == ([], [])


def test_prepare_reports_an_unlistable_dir_as_incomplete(
    home: Path,
    capsys: Cap,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, first = _cli(["--prepare-launch", "--session", _SID], capsys)
    assert (first["complete"], first["unreadable"]) == (True, [])

    def unlistable(path: object) -> list[str]:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(os, "listdir", unlistable)
    status, prepared = _cli(["--prepare-launch", "--session", _SID], capsys)
    assert status == 0 and prepared["complete"] is False
    assert (prepared["hints"], prepared["claims"], prepared["unreadable"]) == ([], [], [])


def test_prepare_reports_an_entry_that_vanishes_after_listing(
    home: Path,
    capsys: Cap,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _cli(["--prepare-launch", "--session", _SID], capsys)
    real_listdir = os.listdir

    def raced(path: int) -> list[str]:
        return [*real_listdir(path), f"{_LAUNCH}.claim"]

    monkeypatch.setattr(os, "listdir", raced)
    _, prepared = _cli(["--prepare-launch", "--session", _SID], capsys)
    assert (prepared["complete"], prepared["unreadable"]) == (True, [_LAUNCH])


def _session_fd(path: Path) -> int:
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY)


def test_statfs_magic_agrees_with_stat(home: Path) -> None:
    done = subprocess.run(
        ["stat", "-f", "-c", "%t", str(home)], capture_output=True, text=True, check=False,
    )
    if done.returncode != 0:
        pytest.skip("coreutils stat is unavailable")
    fd = _session_fd(home)
    try:
        assert reg._statfs_magic(fd) == int(done.stdout.strip(), 16)
    finally:
        os.close(fd)


@pytest.mark.parametrize("magic", [0x6969, 0xFF534D42, 0x65735546, 0x01161970, 0x58465341])
def test_prepare_refuses_a_non_local_filesystem_before_writing(
    home: Path,
    capsys: Cap,
    monkeypatch: pytest.MonkeyPatch,
    magic: int,
) -> None:
    monkeypatch.setattr(reg, "_statfs_magic", lambda fd: magic)
    status, reply = _cli(["--prepare-launch", "--session", _SID], capsys)
    assert (status, reply) == (
        2, {"contract": reg.ERROR, "version": 2, "error": "unsupported-filesystem"},
    )
    assert os.listdir(_session(home)) == [] and _files(home) == {}


@pytest.mark.parametrize("platform", ["darwin", "freebsd14"])
def test_prepare_refuses_outside_linux(
    home: Path,
    capsys: Cap,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    status, reply = _cli(["--prepare-launch", "--session", _SID], capsys)
    assert (status, reply["error"]) == (2, "unsupported-filesystem") and _files(home) == {}


def _mountinfo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str | None) -> None:
    path = tmp_path / "mountinfo"
    if text is not None:
        path.write_text(text)
    monkeypatch.setattr(reg, "_statfs_magic", lambda fd: None)
    monkeypatch.setattr(reg, "_MOUNTINFO", str(path))


@pytest.mark.parametrize("lines,local", [
    (["36 25 {dev} / /home rw,relatime - ext4 /dev/sda1 rw"], True),
    (["36 25 {dev} / /home rw shared:1 master:2 - xfs /dev/sda1 rw"], True),
    (["36 25 {dev} / /a rw - ext3 /dev/sda1 rw", "37 25 {dev} / /b rw - ext3 /dev/sda1 rw"], True),
    (["36 25 {dev} / /home rw - nfs4 server:/home rw"], False),
    (["36 25 {dev} / /home rw - fuse.sshfs host: rw"], False),
    (["36 25 {dev} / /a rw - ext4 /dev/sda1 rw", "37 25 {dev} / /b rw - nfs srv:/b rw"], False),
    (["36 25 0:999999 / /home rw - ext4 /dev/sda1 rw"], False),
    (["36 25 {dev} / /home rw ext4 /dev/sda1 rw"], False),
    (["36 25 {dev} / /home rw -"], False),
    ([], False),
])
def test_mountinfo_fallback_needs_one_local_type(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lines: list[str],
    local: bool,
) -> None:
    info = os.stat(home)
    dev = f"{os.major(info.st_dev)}:{os.minor(info.st_dev)}"
    _mountinfo(tmp_path, monkeypatch, "".join(line.format(dev=dev) + "\n" for line in lines))
    fd = _session_fd(home)
    try:
        assert reg.local_filesystem(fd) is local
    finally:
        os.close(fd)


def test_prepare_refuses_when_no_type_source_is_readable(
    home: Path,
    tmp_path: Path,
    capsys: Cap,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mountinfo(tmp_path, monkeypatch, None)
    status, reply = _cli(["--prepare-launch", "--session", _SID], capsys)
    assert (status, reply["error"]) == (2, "unsupported-filesystem") and _files(home) == {}


def test_fence_creates_retries_and_yields(home: Path, capsys: Cap) -> None:
    _, prepared = _cli(["--prepare-launch", "--session", _SID], capsys)
    recorded = _recorded(prepared)
    claim = _session(home) / f"{_LAUNCH}.claim"
    assert _cli(_fence_argv(recorded), capsys)[1]["result"] == "fenced"
    assert json.loads(claim.read_bytes()) == {"kind": "fence", "token": _TOKEN}
    assert _cli(_fence_argv(recorded), capsys)[1]["result"] == "fenced"
    assert _cli(_fence_argv(recorded, "b" * 32), capsys)[1]["result"] == "claimed"
    assert json.loads(claim.read_bytes()) == {"kind": "fence", "token": _TOKEN}
    claim.write_bytes(b"{unreadable")
    assert _cli(_fence_argv(recorded), capsys)[1]["result"] == "claimed"
    assert claim.read_bytes() == b"{unreadable"


def test_fence_yields_to_a_host_claim(home: Path, capsys: Cap) -> None:
    _, prepared = _cli(["--prepare-launch", "--session", _SID], capsys)
    host = {
        "kind": "host", "host_pid": 4242, "host_start_ticks": 1, "host_sid": 4242,
        "boot_id": _BOOT, "pidns": "pid:[4026531836]", "init_start": None,
    }
    with reg.session_dir(_SID, create=False) as dirfd:
        assert dirfd is not None and reg.create_claim(dirfd, _LAUNCH, host)
        assert not reg.create_claim(dirfd, _LAUNCH, {"kind": "fence", "token": _TOKEN})
    _, reply = _cli(_fence_argv(_recorded(prepared)), capsys)
    assert reply["result"] == "claimed"
    _, listed = _cli(["--list-registrations", "--session", _SID], capsys)
    assert listed["claims"] == [{"launch_id": _LAUNCH, "body": host}]


@pytest.mark.parametrize("change", [
    {"boot_id": "00000000-0000-4000-8000-000000000002"},
    {"pidns": "pid:[1]"},
    {"dir_token": "f" * 32},
    {"init_start": "flip"},
])
def test_fence_on_another_instance_is_unknown_and_creates_nothing(
    home: Path,
    capsys: Cap,
    change: dict[str,
    Any],
) -> None:
    _, prepared = _cli(["--prepare-launch", "--session", _SID], capsys)
    if change.get("init_start") == "flip":
        current = prepared["instance"]["init_start"]
        change = {"init_start": None if current is not None else 7}
    before = _files(home)
    status, reply = _cli(_fence_argv(_recorded(prepared, **change)), capsys)
    assert (status, reply["result"]) == (0, "unknown")
    assert _files(home) == before


def test_fence_without_a_session_dir_is_unknown_and_creates_nothing(
    home: Path,
    capsys: Cap,
) -> None:
    recorded = {"boot_id": _BOOT, "pidns": "pid:[1]", "init_start": None, "dir_token": _TOKEN}
    assert _cli(_fence_argv(recorded), capsys)[1]["result"] == "unknown"
    assert not (home / ".agent-bridge").exists()


def test_concurrent_fences_have_one_winner(home: Path, capsys: Cap) -> None:
    _, prepared = _cli(["--prepare-launch", "--session", _SID], capsys)
    recorded = _recorded(prepared)
    tokens = [f"{index:032x}" for index in range(8)]
    barrier = threading.Barrier(len(tokens))
    results: dict[str, str] = {}

    def fence(token: str) -> None:
        barrier.wait()
        results[token] = str(reg.fence_launch(_SID, _LAUNCH, token, recorded)["result"])

    threads = [threading.Thread(target=fence, args=(token,)) for token in tokens]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    winners = [token for token, result in results.items() if result == "fenced"]
    assert len(winners) == 1 and sorted(results.values()).count("claimed") == 7
    claim = json.loads((_session(home) / f"{_LAUNCH}.claim").read_bytes())
    assert claim == {"kind": "fence", "token": winners[0]}
    assert sorted(os.listdir(_session(home))) == [f"{_LAUNCH}.claim", reg.DIR_TOKEN]


def test_link_success_is_decided_by_link_count(
    home: Path,
    capsys: Cap,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, prepared = _cli(["--prepare-launch", "--session", _SID], capsys)
    real_link = os.link

    def retransmitted(*args: Any, **kwargs: Any) -> None:
        real_link(*args, **kwargs)
        raise FileExistsError(17, "File exists")

    def failed_after_linking(*args: Any, **kwargs: Any) -> None:
        real_link(*args, **kwargs)
        raise OSError(errno.EIO, "Input/output error")

    def refused(*args: Any, **kwargs: Any) -> None:
        raise PermissionError(1, "Operation not permitted")

    host = {
        "kind": "host", "host_pid": 4242, "host_start_ticks": 1, "host_sid": 4242,
        "boot_id": _BOOT, "pidns": "pid:[4026531836]", "init_start": None,
    }
    with reg.session_dir(_SID, create=False) as dirfd:
        assert dirfd is not None
        # Without a read-back (the Host's own claim), only the link count decides.
        for launch, link in ((_LAUNCH, retransmitted), (_OTHER, failed_after_linking)):
            monkeypatch.setattr(os, "link", link)
            assert reg.create_claim(dirfd, launch, host)
            monkeypatch.setattr(os, "link", real_link)
            assert not reg.create_claim(dirfd, launch, host)
        monkeypatch.setattr(os, "link", refused)
        with pytest.raises(PermissionError):
            reg.create_claim(dirfd, "a" * 32, host)
    monkeypatch.setattr(os, "link", retransmitted)
    assert reg.fence_launch(_SID, "b" * 32, _TOKEN, _recorded(prepared))["result"] == "fenced"
    monkeypatch.setattr(os, "link", refused)
    assert reg.fence_launch(_SID, "c" * 32, _TOKEN, _recorded(prepared))["result"] == "unknown"
    claims = [f"{launch}.claim" for launch in (_LAUNCH, _OTHER, "b" * 32)]
    assert sorted(os.listdir(_session(home))) == sorted([*claims, reg.DIR_TOKEN])


def test_remove_launch_files_removes_only_that_launch(home: Path, capsys: Cap) -> None:
    _cli(["--prepare-launch", "--session", _SID], capsys)
    with reg.session_dir(_SID, create=False) as dirfd:
        assert dirfd is not None
        for launch in (_LAUNCH, _OTHER):
            reg.write_registration(
                dirfd, session_id=_SID, launch_id=launch, port=40000, host_pid=4242,
                host_start_ticks=1, host_sid=4242, boot_id=_BOOT,
            )
            reg.create_claim(dirfd, launch, {"kind": "fence", "token": _TOKEN})
        reg.remove_launch_files(dirfd, _LAUNCH)
        reg.remove_launch_files(dirfd, _LAUNCH)
        with pytest.raises(reg.RegistrationError, match="bad-launch"):
            reg.remove_launch_files(dirfd, "../x")
        with pytest.raises(reg.RegistrationError, match="bad-registration"):
            reg.write_registration(
                dirfd, session_id=_SID, launch_id=_LAUNCH, port=0, host_pid=4242,
                host_start_ticks=1, host_sid=4242, boot_id=_BOOT,
            )
    assert sorted(os.listdir(_session(home))) == sorted(
        [f"{_OTHER}.claim", f"{_OTHER}.json", reg.DIR_TOKEN],
    )


def test_same_instance_and_scope() -> None:
    base = {"boot_id": _BOOT, "pidns": "pid:[4026532000]", "init_start": 5, "dir_token": _TOKEN}
    assert reg.same_instance(base, dict(base))
    assert not reg.same_instance(base, {**base, "init_start": None})
    assert not reg.same_instance({**base, "init_start": None}, base)
    assert reg.same_instance({**base, "init_start": None}, {**base, "init_start": None})
    assert not reg.same_instance({**base, "init_start": True}, {**base, "init_start": True})
    assert not reg.same_instance({**base, "dir_token": None}, {**base, "dir_token": None})
    recorded = dict(base)
    del recorded["init_start"]
    assert not reg.same_instance(base, recorded)
    assert reg.instance_scope(base, private_pid_mode=True) == "start"
    assert reg.instance_scope(base, private_pid_mode=False) == "weak"
    assert reg.instance_scope({**base, "init_start": None}, private_pid_mode=True) == "weak"
    initial = {**base, "pidns": reg.INITIAL_PIDNS}
    assert reg.instance_scope(initial, private_pid_mode=True) == "weak"


@pytest.mark.parametrize("data,expected", [
    (b"1 (init) S" + b" 0" * 18 + b" 777 0", 777),
    (b"1 (a) (b c) S" + b" 0" * 18 + b" 778 0", 778),
    ("1 (n\u00e9) S".encode() + b" 0" * 18 + b" 779 0", 779),
    (b"1 (x" + b"y" * 300 + b") S" + b" 0" * 18 + b" 780", 780),
    (b"1 (init) S 0 0", None),
    (b"1 (init) S" + b" 0" * 18 + b" -1 0", None),
    (b"no parenthesis", None),
    (None, None),
])
def test_init_start_parses_the_field_after_the_command_name(
    monkeypatch: pytest.MonkeyPatch,
    data: bytes | None,
    expected: int | None,
) -> None:
    monkeypatch.setattr(reg, "_read_bytes", lambda path, limit: data)
    assert reg._init_start() == expected


@pytest.mark.parametrize("argv", [
    [],
    ["--unknown"],
    ["--prepare-launch"],
    ["--prepare-launch", "--session", "-bad"],
    ["--prepare-launch", "--session", "a/b"],
    ["--prepare-launch", "--session", "x" * 129],
    ["--prepare-launch", "--sess", _SID],
    ["--prepare-launch", "--session", _SID, "--session", "sid-2"],
    ["--prepare-launch", "--session=sid-2", "--session", _SID],
    ["--identity", "--session", _SID],
    ["--fence-launch", "--session", _SID, "--launch-id", _LAUNCH, "--token", _TOKEN,
     "--boot-id", _BOOT, "--pidns", "pid:[1]", "--dir-token", _TOKEN, "--init-start", "-1"],
])
def test_bad_arguments_are_one_value_free_error(home: Path, capsys: Cap, argv: list[str]) -> None:
    status, reply = _cli(argv, capsys)
    assert (status, reply) == (2, {"contract": reg.ERROR, "version": 2, "error": "bad-arguments"})
    assert not (home / ".agent-bridge").exists()


def test_identity_reports_boot_and_machine_ids(capsys: Cap) -> None:
    status, reply = _cli(["--identity"], capsys)
    assert status == 0 and reply["contract"] == reg.IDENTITY
    assert set(reply) == {"contract", "version", "boot_id", "machine_id"}


def test_launcher_dispatches_registration_subcommands(home: Path, capsys: Cap) -> None:
    assert launcher._REGISTRATION_COMMANDS == reg.COMMANDS
    with pytest.raises(SystemExit) as stopped:
        launcher.main(["--list-registrations", "--session", _SID])
    assert stopped.value.code == 0
    assert json.loads(capsys.readouterr().out)["contract"] == reg.REGISTRATION_LIST


def test_real_bundle_runs_the_registration_subcommands(home: Path, tmp_path: Path) -> None:
    from agent_remote_driver.session_host.bundle import build_session_host_bundle

    bundle, _ = build_session_host_bundle(tmp_path / "bundles")
    env = {"HOME": str(home), "PATH": os.environ.get("PATH", "")}

    def run(*argv: str) -> tuple[int, dict[str, Any]]:
        done = subprocess.run(
            [sys.executable, "-I", "-S", str(bundle), *argv],
            env=env, capture_output=True, timeout=60, check=False,
        )
        return done.returncode, json.loads(done.stdout)

    status, prepared = run("--prepare-launch", "--session", _SID)
    assert status == 0 and prepared["contract"] == reg.PREPARE
    status, fenced = run(*_fence_argv(_recorded(prepared))[0:])
    assert (status, fenced["result"]) == (0, "fenced")
    status, listed = run("--list-registrations", "--session", _SID)
    assert listed["claims"] == [{"launch_id": _LAUNCH, "body": {"kind": "fence", "token": _TOKEN}}]
    assert run("--prepare-launch", "--session", "a/b") == (
        2, {"contract": reg.ERROR, "version": 2, "error": "bad-arguments"},
    )


@pytest.mark.parametrize("text", [
    '{"a": 1, "a": 2}',
    '{"a": {"b": 1, "b": 1}}',
    '[{"a": 1, "a": 1}]',
    '{"a": NaN}',
    '{"a": Infinity}',
    '{"a": -Infinity}',
    '{"a": 1e999}',
    "[" * 100000 + "]" * 100000,
    b'{"a": "\xff"}',
    "{",
])
def test_strict_loads_rejects_without_echo_or_chain(text: str | bytes) -> None:
    try:
        raise RuntimeError("caller context")
    except RuntimeError:
        with pytest.raises(StrictJsonError) as caught:
            strict_loads(text)
    error = caught.value
    assert error.__cause__ is None and error.__context__ is None
    assert error.__suppress_context__
    assert '"a"' not in str(error)


def test_strict_loads_accepts_plain_json() -> None:
    assert strict_loads(b'{"a": [1, 2.5, "x", null, true]}') == {"a": [1, 2.5, "x", None, True]}
    assert strict_loads('{"a": {"b": 1}, "c": {"b": 2}}') == {"a": {"b": 1}, "c": {"b": 2}}


def test_main_reports_io_errors_without_values(
    capsys: Cap,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(argv: list[str]) -> dict[str, object]:
        raise PermissionError(13, "denied", "/secret/path")

    monkeypatch.setattr(reg, "_dispatch", fail)
    status = reg.main(["--identity"])
    out = capsys.readouterr().out
    assert status == 2 and json.loads(out)["error"] == "io-error" and "secret" not in out


def test_registration_output_is_one_line(capsys: Cap, monkeypatch: pytest.MonkeyPatch) -> None:
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stream)
    reg.main(["--identity"])
    assert stream.getvalue().count("\n") == 1
