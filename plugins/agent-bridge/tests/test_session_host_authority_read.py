"""Every far-side authority read goes through one no-follow, nonblocking reader.

Startup recovery, the readiness poll, the host-owned stop and the read-only
probe classify the authority file the same way: only a well-formed absent
reply is absent. A symlink (even a dangling one), a FIFO or any other
non-regular entry is unreadable, and so is a parent directory that cannot be
reached -- a dangling link on the way is not a missing file -- so recovery
keeps ownership instead of reading it as a completed stop. An answer read from
a directory that the parent path no longer names -- replaced, or a linked home
redirected, between the two lookups -- is unreadable too. A repeated name or
a non-finite number makes a record or reply unusable. The far side runs for
real where it can.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest
from test_hosted_remote_stop import NONCE, linux_only
from test_session_host_abort_evidence import _LocalFarSide, _spawner

from agent_bridge.session_host import spawner as sp
from agent_bridge.session_host.authority_read import (
    LOAD_SNIPPET,
    MAX_AUTHORITY_BYTES,
    READ_MARKER,
    AuthorityRead,
    authority_read_command,
    parse_authority_read,
)
from agent_bridge.session_host.far_side_fields import MAX_PID, MAX_PORT
from agent_bridge.session_host.remote_stop import STOP_MARKER
from agent_bridge.session_host.ssh_probe import probe_host

_UNREADABLE = AuthorityRead("unreadable")
_MALFORMED = AuthorityRead("malformed")


def _reply(status: object, record: object = None, **extra: object) -> str:
    return READ_MARKER + json.dumps({"authority": status, "record": record, **extra})


@pytest.mark.parametrize(("returncode", "output", "expected"), [
    (0, _reply("absent"), AuthorityRead("absent")),
    (0, _reply("absent") + "\n", AuthorityRead("absent")),
    (0, "login banner\n" + _reply("absent"), AuthorityRead("absent")),
    (0, _reply("unreadable"), _UNREADABLE),
    (0, _reply("malformed"), _MALFORMED),
    (0, _reply("present", '{"pid": 7}'), AuthorityRead("present", {"pid": 7})),
    # A lone surrogate carried by a JSON escape is counted, not raised.
    (0, _reply("present", '{"a": "\ud800"}'), AuthorityRead("present", {"a": "\ud800"})),
    # Anything but one exact final-line verdict is unreadable, never absent.
    (1, _reply("absent"), _UNREADABLE),
    (None, _reply("absent"), _UNREADABLE),
    (0, "", _UNREADABLE),
    (0, _reply("absent") + "\ntrailing", _UNREADABLE),
    (0, _reply("absent") + "\n\n", _UNREADABLE),
    (0, _reply("absent") + "\n" + _reply("absent"), _UNREADABLE),
    (0, "note " + _reply("absent"), _UNREADABLE),
    (0, "note " + READ_MARKER + "\n" + _reply("absent"), _UNREADABLE),
    # Only framing lines are checked: a record may carry the marker as text.
    (0, _reply("present", json.dumps({"cwd": "/w/" + READ_MARKER})),
     AuthorityRead("present", {"cwd": "/w/" + READ_MARKER})),
    (0, "banner\n" + _reply("present", json.dumps({"cwd": READ_MARKER})) + "\n",
     AuthorityRead("present", {"cwd": READ_MARKER})),
    (0, _reply("absent", extra=1), _UNREADABLE),
    (0, _reply("gone"), _UNREADABLE),
    (0, _reply(["absent"]), _UNREADABLE),
    (0, _reply("absent", "{}"), _UNREADABLE),
    (0, _reply("unreadable", "{}"), _UNREADABLE),
    (0, READ_MARKER + "[" * 100_000, _UNREADABLE),
    # A present reply needs a JSON object within the size bound.
    (0, _reply("present"), _MALFORMED),
    (0, _reply("present", "[1]"), _MALFORMED),
    (0, _reply("present", "{bad"), _MALFORMED),
    (0, _reply("present", "[" * 100_000), _MALFORMED),
    (0, _reply("present", json.dumps({"a": "x" * MAX_AUTHORITY_BYTES})), _MALFORMED),
    # Strict JSON: a repeated name or a non-finite number is never resolved.
    (0, _reply("present", '{"pid": 7, "pid": 8}'), _MALFORMED),
    (0, _reply("present", '{"a": {"b": 1, "b": 2}}'), _MALFORMED),
    (0, _reply("present", '{"pid": NaN}'), _MALFORMED),
    (0, _reply("present", '{"pid": 1e999}'), _MALFORMED),
    (0, READ_MARKER + '{"authority": "present", "authority": "absent", "record": null}',
     _UNREADABLE),
    (0, READ_MARKER + '{"authority": "absent", "record": null, "record": null}', _UNREADABLE),
])
def test_only_one_exact_reply_is_absent_or_present(
    returncode: object, output: str, expected: AuthorityRead,
) -> None:
    assert parse_authority_read(returncode, output) == expected


def test_an_unchecked_path_never_builds_a_command() -> None:
    with pytest.raises(ValueError):
        authority_read_command("relative/host.json")


async def _read(path: Path) -> AuthorityRead:
    rc, out, _err = await _LocalFarSide().run(authority_read_command(str(path)), raw_stdout=True)
    return parse_authority_read(rc, out)


def _entry(root: Path, kind: str) -> Path:
    path = root / "host-s1.json"
    target = root / "elsewhere.json"
    target.write_text(json.dumps({"session_id": "s1", "nonce": NONCE}))
    if kind == "regular":
        path.write_text(json.dumps({"session_id": "s1", "nonce": NONCE}))
    elif kind == "symlink":
        path.symlink_to(target)
    elif kind == "dangling":
        path.symlink_to(root / "never-written.json")
    elif kind == "fifo":
        if sys.platform == "win32":
            pytest.skip("POSIX FIFO required")
        os.mkfifo(path)
    elif kind == "directory":
        path.mkdir()
    elif kind == "oversize":
        path.write_text(json.dumps({"pad": "x" * MAX_AUTHORITY_BYTES}))
    elif kind == "deep":
        path.write_text("[" * 100_000)
    elif kind == "list":
        path.write_text("[1]")
    elif kind == "binary":
        path.write_bytes(b"\xff\xfe{}")
    elif kind == "duplicate":
        path.write_text('{"session_id": "s2", "nonce": "x", "session_id": "s1"}')
    elif kind == "nonfinite":
        path.write_text('{"session_id": "s1", "port": Infinity}')
    return path


def _under_parent(root: Path, kind: str) -> Path:
    """An authority path whose parent directory has shape ``kind``."""
    record = json.dumps({"session_id": "s1", "nonce": NONCE})
    hosts = root / "hosts"
    if kind == "missing":
        # A fresh or rebuilt home where no launch ever made the directory.
        return hosts / "host-s1.json"
    if kind == "missing-ancestor":
        return root / "state" / "hosts" / "host-s1.json"
    if kind == "dangling":
        hosts.symlink_to(root / "unmounted")
    elif kind == "dangling-ancestor":
        (root / "state").symlink_to(root / "unmounted")
        return root / "state" / "hosts" / "host-s1.json"
    elif kind == "loop":
        hosts.symlink_to(hosts)
    elif kind == "file":
        hosts.write_text(record)
    elif kind == "linked":
        # A link that resolves is followed, as the launch's own mkdir followed it.
        (root / "real").mkdir()
        (root / "real" / "host-s1.json").write_text(record)
        hosts.symlink_to(root / "real")
    return hosts / "host-s1.json"


@linux_only
@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "status"), [
    ("regular", "present"),
    ("missing", "absent"),
    ("symlink", "unreadable"),
    ("dangling", "unreadable"),
    ("fifo", "unreadable"),
    ("directory", "unreadable"),
    ("oversize", "malformed"),
    ("deep", "malformed"),
    ("list", "malformed"),
    ("binary", "malformed"),
    ("duplicate", "malformed"),
    ("nonfinite", "malformed"),
])
async def test_the_far_side_reader_never_follows_or_blocks(
    tmp_path: Path, kind: str, status: str,
) -> None:
    read = await asyncio.wait_for(_read(_entry(tmp_path, kind)), timeout=60)

    assert read.status == status
    assert (read.record is not None) is (status == "present")


@linux_only
@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "status"), [
    ("missing", "absent"),
    ("missing-ancestor", "absent"),
    ("dangling", "unreadable"),
    ("dangling-ancestor", "unreadable"),
    ("loop", "unreadable"),
    ("file", "unreadable"),
    ("linked", "present"),
])
async def test_only_the_entrys_own_lookup_can_report_it_absent(
    tmp_path: Path, kind: str, status: str,
) -> None:
    read = await asyncio.wait_for(_read(_under_parent(tmp_path, kind)), timeout=60)

    assert read.status == status


@linux_only
@pytest.mark.asyncio
@pytest.mark.parametrize(("record", "status"), [(True, "present"), (False, "absent")])
async def test_a_search_only_directory_above_the_authority_still_reads(
    tmp_path: Path, record: bool, status: str,
) -> None:
    # A home or ancestor the user may pass through but not list (0711) is
    # walked the way a path lookup walks it: the answer is unchanged.
    if sys.platform != "win32" and os.geteuid() == 0:
        pytest.skip("directory permissions do not bind root")
    home = tmp_path / "home"
    (home / "hosts").mkdir(parents=True)
    if record:
        (home / "hosts" / "host-s1.json").write_text(
            json.dumps({"session_id": "s1", "nonce": NONCE}))
    home.chmod(0o311)
    try:
        read = await asyncio.wait_for(_read(home / "hosts" / "host-s1.json"), timeout=60)
    finally:
        home.chmod(0o700)

    assert read.status == status


@linux_only
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["fifo", "dangling", "symlink", "directory", "deep"])
async def test_recovery_keeps_ownership_unless_the_authority_is_absent(
    tmp_path: Path, kind: str,
) -> None:
    (tmp_path / "hosts").mkdir()
    _entry(tmp_path / "hosts", kind)
    transport = _LocalFarSide()

    with pytest.raises(ConnectionError, match="authority (unreadable|malformed)"):
        await asyncio.wait_for(_spawner(transport, tmp_path).recover_record("s1"), timeout=60)

    assert transport.reads == 1
    assert transport.stops == []


@linux_only
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["dangling", "dangling-ancestor", "loop", "file"])
async def test_recovery_keeps_ownership_when_the_parent_is_unreachable(
    tmp_path: Path, kind: str,
) -> None:
    # The spawner's authority lives under ``<remote_dir>/hosts``.
    remote_dir = tmp_path / "remote"
    remote_dir.mkdir()
    if kind == "dangling-ancestor":
        remote_dir.rmdir()
        remote_dir.symlink_to(tmp_path / "unmounted")
    else:
        _under_parent(remote_dir, kind)
    transport = _LocalFarSide()

    with pytest.raises(ConnectionError, match="authority unreadable"):
        await asyncio.wait_for(_spawner(transport, remote_dir).recover_record("s1"), timeout=60)

    assert transport.reads == 1
    assert transport.stops == []


# POSIX-only flag; the cases that use it skip elsewhere.
_O_DIRECTORY: int = getattr(os, "O_DIRECTORY", 0)


class _SwapBetweenLookups:
    """``os`` for the far-side snippet: runs ``swap`` just before one lookup
    made relative to an open directory -- the walk's open of the component
    ``before``, or by default the entry's own lookup."""

    def __init__(self, swap: Callable[[], None], before: str | None = None) -> None:
        self._swap: Callable[[], None] | None = swap
        self._before = before

    def __getattr__(self, name: str) -> Any:
        return getattr(os, name)

    def open(self, path: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        due = path == self._before if self._before else not flags & _O_DIRECTORY
        if dir_fd is not None and due and self._swap is not None:
            swap, self._swap = self._swap, None
            swap()
        return os.open(path, flags, mode, dir_fd=dir_fd)


def _load_across_swap(
    name: Path, swap: Callable[[], None], before: str | None = None,
) -> tuple[object, str, str]:
    namespace: dict[str, Any] = {
        "json": json, "stat": stat, "os": _SwapBetweenLookups(swap, before),
    }
    exec(LOAD_SNIPPET, namespace)
    return cast("tuple[object, str, str]", namespace["load"](str(name)))


def _swapped_parent(root: Path, kind: str) -> tuple[Path, Callable[[], None]]:
    """An authority path and a change to its parent between the two lookups."""
    live = json.dumps({"session_id": "s1", "nonce": NONCE})
    hosts = root / "hosts"

    def replace_directory() -> None:
        hosts.rename(root / "hosts-old")
        hosts.mkdir()
        (hosts / "host-s1.json").write_text(live)

    if kind == "replaced-empty":
        hosts.mkdir()
        return hosts / "host-s1.json", replace_directory
    if kind == "replaced-stale":
        hosts.mkdir()
        (hosts / "host-s1.json").write_text(json.dumps({"session_id": "s1", "nonce": "old"}))
        return hosts / "host-s1.json", replace_directory
    if kind == "removed":
        hosts.mkdir()

        def remove_directory() -> None:
            hosts.rename(root / "hosts-old")

        return hosts / "host-s1.json", remove_directory
    # A linked home redirected to another directory holding the live record.
    (root / "real-a").mkdir()
    (root / "real-b").mkdir()
    (root / "real-b" / "host-s1.json").write_text(live)
    hosts.symlink_to(root / "real-a")

    def redirect() -> None:
        (root / "hosts-next").symlink_to(root / "real-b")
        (root / "hosts-next").replace(hosts)

    return hosts / "host-s1.json", redirect


@linux_only
@pytest.mark.parametrize(
    "kind", ["replaced-empty", "replaced-stale", "removed", "redirected-link"],
)
def test_an_answer_from_a_directory_the_path_no_longer_names_is_unreadable(
    tmp_path: Path, kind: str,
) -> None:
    name, swap = _swapped_parent(tmp_path, kind)

    record, problem, _text = _load_across_swap(name, swap)

    assert (record, problem) == (None, "authority unreadable")


@linux_only
@pytest.mark.parametrize(("change", "expected"), [
    ("left-dangling", "authority unreadable"),
    ("redirected", "authority unreadable"),
    ("unchanged", "authority absent"),
])
def test_a_missing_component_under_a_changed_link_is_unreadable(
    tmp_path: Path, change: str, expected: str,
) -> None:
    # The walk has opened the linked home's directory; the link then changes
    # before the next component's lookup reports it missing. That directory
    # is no longer what the path names, so its missing component proves
    # nothing about the authority.
    (tmp_path / "real-a").mkdir()
    (tmp_path / "real-b" / "hosts").mkdir(parents=True)
    (tmp_path / "real-b" / "hosts" / "host-s1.json").write_text(
        json.dumps({"session_id": "s1", "nonce": NONCE}))
    home = tmp_path / "home"
    home.symlink_to(tmp_path / "real-a")

    def relink() -> None:
        if change == "unchanged":
            return
        target = tmp_path / ("unmounted" if change == "left-dangling" else "real-b")
        (tmp_path / "home-next").symlink_to(target)
        (tmp_path / "home-next").replace(home)

    record, problem, _text = _load_across_swap(home / "hosts" / "host-s1.json", relink, "hosts")

    assert (record, problem) == (None, expected)


@linux_only
@pytest.mark.parametrize(("record", "linked", "expected"), [
    (False, False, "authority absent"),
    (True, False, ""),
    (False, True, "authority absent"),
    (True, True, ""),
], ids=["absent", "present", "linked-absent", "linked-present"])
def test_an_unchanged_parent_keeps_its_answer(
    tmp_path: Path, record: bool, linked: bool, expected: str,
) -> None:
    real = tmp_path / ("real" if linked else "hosts")
    real.mkdir()
    if linked:
        (tmp_path / "hosts").symlink_to(real)
    if record:
        (real / "host-s1.json").write_text(json.dumps({"session_id": "s1", "nonce": NONCE}))

    _record, problem, _text = _load_across_swap(tmp_path / "hosts" / "host-s1.json", lambda: None)

    assert problem == expected


@linux_only
@pytest.mark.asyncio
@pytest.mark.parametrize("hosts", [True, False], ids=["empty-directory", "never-made"])
async def test_recovery_gives_up_only_on_an_absent_authority(tmp_path: Path, hosts: bool) -> None:
    if hosts:
        (tmp_path / "hosts").mkdir()
    transport = _LocalFarSide()

    assert await _spawner(transport, tmp_path).recover_record("s1") is None
    assert transport.reads == 1


@linux_only
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["fifo", "dangling", "regular"])
async def test_the_ready_poll_waits_through_an_unusable_authority(
    tmp_path: Path, kind: str,
) -> None:
    # ``regular`` names this launch but carries no port or processes yet.
    path = _entry(tmp_path, kind)
    transport = _LocalFarSide()
    spawner = sp.CodeSpaceSpawner(
        cast(sp.RemoteTransport, transport), remote_dir=str(tmp_path), ready_timeout=1.5,
    )

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(
            spawner._poll_state(str(path), str(tmp_path / "host.log"),
                                session_id="s1", nonce=NONCE),
            timeout=60,
        )
    assert transport.reads >= 2


@linux_only
@pytest.mark.asyncio
async def test_a_record_naming_the_marker_is_read_and_ready(tmp_path: Path) -> None:
    # The marker inside the record's own text is not a framing line: the far
    # side reads it as present and the ready poll accepts it.
    record = {
        "session_id": "s1", "nonce": NONCE, "port": 51000, "pid": 7, "child_pid": 8,
        "cwd": f"/w/{READ_MARKER}\n{READ_MARKER}",
    }
    path = tmp_path / "host-s1.json"
    path.write_text(json.dumps(record))
    spawner = sp.CodeSpaceSpawner(
        cast(sp.RemoteTransport, _LocalFarSide()), remote_dir=str(tmp_path), ready_timeout=5,
    )

    read = await asyncio.wait_for(_read(path), timeout=60)
    ready = await asyncio.wait_for(
        spawner._poll_state(str(path), str(tmp_path / "host.log"), session_id="s1", nonce=NONCE),
        timeout=60,
    )

    assert read == AuthorityRead("present", record)
    assert ready == record


class _ReadyReader:
    """Answers every authority read with one present record."""

    boundary = "container"

    def __init__(self, ready: dict[str, Any]) -> None:
        self.ready = ready
        self.reads = 0

    async def run(self, command: str, **_kwargs: object) -> tuple[int, str, str]:
        if READ_MARKER not in command:
            return 0, "", ""
        self.reads += 1
        record = {"session_id": "s1", "nonce": NONCE, **self.ready}
        return 0, _reply("present", json.dumps(record)), ""


@pytest.mark.asyncio
@pytest.mark.parametrize("ready", [
    {"port": True, "pid": 7, "child_pid": 8},
    {"port": 51000, "pid": "7", "child_pid": 8},
    {"port": 51000, "pid": 7, "child_pid": 0},
    {"port": 51000, "pid": 7, "child_pid": 8, "protocol_version": "1"},
    # The same bounds the verified stop and recovery accept: a port the
    # forward cannot reach or a PID the stop would refuse is never ready.
    {"port": 0, "pid": 7, "child_pid": 8},
    {"port": MAX_PORT + 1, "pid": 7, "child_pid": 8},
    {"port": 51000, "pid": 1, "child_pid": 8},
    {"port": 51000, "pid": 7, "child_pid": 1},
    {"port": 51000, "pid": MAX_PID + 1, "child_pid": 8},
    {"port": 51000, "pid": 7, "child_pid": MAX_PID + 1},
])
async def test_the_ready_poll_needs_positive_integer_fields(ready: dict[str, Any]) -> None:
    reader = _ReadyReader(ready)
    spawner = sp.CodeSpaceSpawner(
        cast(sp.RemoteTransport, reader), remote_dir="/srv/agent", ready_timeout=1.0,
    )
    with pytest.raises(TimeoutError):
        await spawner._poll_state("/srv/agent/hosts/host-s1.json", "/srv/agent/host.log",
                                  session_id="s1", nonce=NONCE)
    assert reader.reads >= 2


@pytest.mark.asyncio
@pytest.mark.parametrize("ready", [
    {"port": 1, "pid": 2, "child_pid": 2},
    {"port": MAX_PORT, "pid": MAX_PID, "child_pid": MAX_PID},
])
async def test_the_ready_poll_accepts_the_bounds(ready: dict[str, Any]) -> None:
    spawner = sp.CodeSpaceSpawner(
        cast(sp.RemoteTransport, _ReadyReader(ready)), remote_dir="/srv/agent", ready_timeout=5.0,
    )
    data = await spawner._poll_state("/srv/agent/hosts/host-s1.json", "/srv/agent/host.log",
                                     session_id="s1", nonce=NONCE)
    assert data == {"session_id": "s1", "nonce": NONCE, **ready}


class _Verdicts:
    """Answers each stop request with the next scripted verdict body."""

    boundary = "container"

    def __init__(self, *verdicts: dict[str, object]) -> None:
        self.verdicts = list(verdicts)
        self.requests = 0

    async def run(self, command: str, **_kwargs: object) -> tuple[int, str, str]:
        assert STOP_MARKER in command
        self.requests += 1
        return 0, STOP_MARKER + json.dumps(self.verdicts.pop(0)), ""


@pytest.mark.asyncio
@pytest.mark.parametrize(("verdict", "confirmed"), [
    ({"state": "gone", "reason": "host exited"}, True),
    ({"state": "gone", "reason": "far side rebooted"}, True),
    # Only a positive exit reason confirms a launch gone.
    ({"state": "gone", "reason": "host did not exit"}, False),
    ({"state": "pending", "reason": "host did not exit"}, False),
    # A stop never reports on the authority file; a reply that does is not
    # this script's.
    ({"state": "gone", "reason": "host exited", "authority": "retired"}, False),
])
async def test_launch_cleanup_is_one_stop_confirmed_only_by_its_own_verdict(
    tmp_path: Path, verdict: dict[str, object], confirmed: bool,
) -> None:
    transport = _Verdicts(verdict)

    assert await _spawner(transport, tmp_path)._abort_remote_launch(
        str(tmp_path / "hosts" / "host-s1.json"), "s1", expected_nonce=NONCE,
    ) is confirmed
    assert transport.requests == 1


@linux_only
@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "status"), [
    ("symlink", "unreadable"),
    ("dangling", "unreadable"),
    ("fifo", "unreadable"),
    ("deep", "malformed"),
    ("duplicate", "malformed"),
    ("dangling-parent", "unreadable"),
])
async def test_the_probe_shares_the_reader(tmp_path: Path, kind: str, status: str) -> None:
    class Local:
        async def run(self, command: str, *, timeout: float = 60.0) -> tuple[int, str, str]:
            rc, out, err = await _LocalFarSide().run(command, raw_stdout=True)
            return rc, out, err

    if kind == "dangling-parent":
        path = _under_parent(tmp_path, "dangling")
    else:
        path = _entry(tmp_path, kind)
    probe = await asyncio.wait_for(probe_host(Local(), str(path), []), timeout=60)

    assert probe.authority == status
