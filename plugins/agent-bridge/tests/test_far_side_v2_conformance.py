"""Bridge parsers and command builders against the real far-side registration CLI."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shlex
import sys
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

from agent_bridge.session_host import far_side_v2 as fs

_SID = "sid-1"
_LAUNCH = "0123456789abcdef0123456789abcdef"
_OTHER = "fedcba9876543210fedcba9876543210"
_TOKEN = "a" * 32
_BOOT = "00000000-0000-4000-8000-000000000001"
_BUNDLE = "/home/u/.cache/agent-bridge/session-host/bundle.pyz"
Cap = pytest.CaptureFixture[str]


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    path.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(path))
    return path


def _run(command: str, capsys: Cap) -> tuple[int, str]:
    """Run a bridge-built command line through the producer's own entry point."""
    argv = shlex.split(command)
    assert argv[:4] == ["python3", "-I", "-S", _BUNDLE]
    status = reg.main(argv[4:])
    # Shell startup output precedes the reply; the parsers read the last line.
    return status, "motd from a login shell\n" + capsys.readouterr().out


def _prepare(capsys: Cap) -> fs.Prepared:
    return fs.parse_prepare(*_run(fs.prepare_command(_BUNDLE, _SID), capsys), session_id=_SID)


def _write(launch_id: str, claim: dict[str, Any] | None = None) -> None:
    with reg.session_dir(_SID, create=False) as dirfd:
        assert dirfd is not None
        reg.write_registration(
            dirfd, session_id=_SID, launch_id=launch_id, port=40000, host_pid=4242,
            host_start_ticks=123456, host_sid=4242, boot_id=_BOOT,
        )
        if claim is not None:
            assert reg.create_claim(dirfd, launch_id, claim)


def _host_claim(instance: dict[str, object]) -> dict[str, Any]:
    return {
        "kind": "host", "host_pid": 4242, "host_start_ticks": 123456, "host_sid": 4242,
        "boot_id": _BOOT, "pidns": instance["pidns"], "init_start": instance["init_start"],
    }


@pytest.mark.usefixtures("home")
def test_prepare_reply_parses_and_records_a_complete_instance(capsys: Cap) -> None:
    prepared = _prepare(capsys)
    assert prepared.uid == os.geteuid() and prepared.complete
    assert (prepared.hints, prepared.claims, prepared.unreadable) == ((), (), ())
    assert fs.same_instance(prepared.instance, prepared.instance)
    again = _prepare(capsys)
    assert fs.same_instance(again.instance, prepared.instance)


@pytest.mark.usefixtures("home")
def test_list_reply_carries_hints_and_both_claim_kinds(capsys: Cap) -> None:
    prepared = _prepare(capsys)
    _write(_LAUNCH, _host_claim(prepared.instance))
    _write(_OTHER, {"kind": "fence", "token": _TOKEN})
    listing = fs.parse_list(*_run(fs.list_command(_BUNDLE, _SID), capsys), session_id=_SID)
    assert fs.same_instance(listing.instance, prepared.instance)
    assert {hint["launch_id"] for hint in listing.hints} == {_LAUNCH, _OTHER}
    assert len(listing.hints) == 2
    hint = next(hint for hint in listing.hints if hint["launch_id"] == _LAUNCH)
    assert (hint["port"], hint["host_pid"], hint["host_start_ticks"]) == (40000, 4242, 123456)
    kinds = {claim["launch_id"]: fs._obj(claim["body"])["kind"] for claim in listing.claims}
    assert kinds == {_LAUNCH: "host", _OTHER: "fence"}


@pytest.mark.usefixtures("home")
def test_list_of_an_absent_session_dir_is_empty_with_no_dir_token(capsys: Cap) -> None:
    listing = fs.parse_list(*_run(fs.list_command(_BUNDLE, _SID), capsys), session_id=_SID)
    assert (listing.hints, listing.claims, listing.instance["dir_token"]) == ((), (), None)


@pytest.mark.usefixtures("home")
def test_fence_replies_parse_for_every_result(capsys: Cap) -> None:
    prepared = _prepare(capsys)
    recorded = prepared.instance

    def fence(token: str, instance: dict[str, object]) -> fs.Fence:
        command = fs.fence_command(_BUNDLE, _SID, _LAUNCH, token, instance)
        return fs.parse_fence(*_run(command, capsys))

    first = fence(_TOKEN, recorded)
    assert first.result == "fenced" and first.instance is not None
    assert fs.same_instance(first.instance, recorded)
    assert fence(_TOKEN, recorded).result == "fenced"
    assert fence("b" * 32, recorded).result == "claimed"
    moved = {**recorded, "dir_token": "c" * 32}
    other = fs.fence_command(_BUNDLE, _SID, _OTHER, _TOKEN, moved)
    assert fs.parse_fence(*_run(other, capsys)).result == "unknown"


@pytest.mark.usefixtures("home")
def test_fence_yields_to_a_host_claim_written_by_the_launch(capsys: Cap) -> None:
    prepared = _prepare(capsys)
    _write(_LAUNCH, _host_claim(prepared.instance))
    command = fs.fence_command(_BUNDLE, _SID, _LAUNCH, _TOKEN, prepared.instance)
    assert fs.parse_fence(*_run(command, capsys)).result == "claimed"


def test_identity_reply_parses(capsys: Cap) -> None:
    identity = fs.parse_identity(*_run(fs.identity_command(_BUNDLE), capsys))
    assert identity.boot_id == reg._boot_id() and identity.machine_id == reg._machine_id()


@pytest.mark.usefixtures("home")
def test_a_producer_error_reply_parses_as_a_refusal(
    capsys: Cap, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reg, "local_filesystem", lambda _dirfd: False)
    with pytest.raises(fs.FarSideRefusal) as error:
        _prepare(capsys)
    assert error.value.code == "unsupported-filesystem"


def test_every_producer_registration_error_is_known_to_the_bridge() -> None:
    source = Path(reg.__file__).read_text(encoding="utf-8")
    raised = set(re.findall(r'RegistrationError\("([a-z-]+)"\)', source))
    assert raised and raised | {"io-error"} <= fs.REGISTRATION_ERRORS
