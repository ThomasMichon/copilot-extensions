"""Refused remote forwards, read from an OpenSSH client's stderr."""

from __future__ import annotations

import pytest

from ssh_manager.forward_failure import (
    RemoteForwardFailure,
    failed_requested_forwards,
    remote_forward_failures,
)
from ssh_manager.forward_ownership import (
    STRICT,
    ForwardingPlan,
    check_effective_launch,
    plan_forwarding,
)

_FATAL = RemoteForwardFailure(20417, None, fatal=True)


@pytest.mark.parametrize(("stderr", "expected"), [
    (b"Error: remote port forwarding failed for listen port 20417\r\n", (_FATAL,)),
    ("Error: remote port forwarding failed for listen port 20417\n", (_FATAL,)),
    ("ssh: Error: remote port forwarding failed for listen port 20417\r\n", (_FATAL,)),
    ("ERROR: Remote port forwarding failed for listen port 20417", (_FATAL,)),
    ("Warning: remote port forwarding failed for listen port 20417\r\n",
     (RemoteForwardFailure(20417, None, fatal=False),)),
    ("Warning: remote port forwarding failed for listen path /run/far.sock\r\n",
     (RemoteForwardFailure(None, "/run/far.sock", fatal=False),)),
    ("Warning: remote port forwarding failed for listen port 7001\r\n"
     "Error: remote port forwarding failed for listen port 20417\r\n",
     (RemoteForwardFailure(7001, None, fatal=False), _FATAL)),
    (b"\xff\xfe noise\r\nError: remote port forwarding failed for listen port 20417\r\n",
     (_FATAL,)),
    ("", ()),
    ("Connection closed by 127.0.0.1 port 22\r\n", ()),
    ("kex_exchange_identification: read: Connection reset by peer\r\n", ()),
    ("Error: remote port forwarding failed for listen port 123456\r\n", ()),
    ("remote port forwarding failed\r\n", ()),
])
def test_refused_forwards_are_read_from_stderr(
    stderr: str | bytes, expected: tuple[RemoteForwardFailure, ...],
) -> None:
    assert remote_forward_failures(stderr) == expected


def test_refusals_map_to_requests_by_far_side_port() -> None:
    requested = [
        "-R 20417:127.0.0.1:9857",
        "-R [::1]:20418:127.0.0.1:1",
        "-R 20419:127.0.0.1:20417",
        "-L 20417:127.0.0.1:22",
    ]
    stderr = (
        "Warning: remote port forwarding failed for listen port 20418\r\n"
        "Warning: remote port forwarding failed for listen path /run/far.sock\r\n"
        "Error: remote port forwarding failed for listen port 20417\r\n"
    )
    # The far-side port identifies a request; its local port never does.
    assert failed_requested_forwards(stderr, requested) == tuple(requested[:2])
    assert failed_requested_forwards(b"", requested) == ()
    assert failed_requested_forwards(stderr, []) == ()


_AUDIBLE = ForwardingPlan((*STRICT.options, "-o", "LogLevel=FATAL"))


@pytest.mark.parametrize(("declared", "requested", "expected"), [
    ((("loglevel", "QUIET"),), ["-R 20417:127.0.0.1:2"], _AUDIBLE),
    ((("loglevel", "SILENT"),), ["-R 20417:127.0.0.1:2"], _AUDIBLE),
    ((("loglevel", "QUIET"),), [], STRICT),
    ((("loglevel", "ERROR"),), ["-R 20417:127.0.0.1:2"], STRICT),
    ((("loglevel", "QUIET"), ("remoteforward", "7001 [127.0.0.1]:1")),
     ["-R 20417:127.0.0.1:2"],
     ForwardingPlan(("-o", "ClearAllForwardings=no"),
                    forwards=(("remoteforward", "7001 [127.0.0.1]:1"),))),
])
def test_owned_forwards_are_never_refused_silently(
    declared: tuple[tuple[str, str], ...], requested: list[str], expected: ForwardingPlan,
) -> None:
    """A quiet profile still reports the fatal refusal of a forward the client owns."""
    assert plan_forwarding("peer", declared, requested) == expected


@pytest.mark.parametrize("level", ["QUIET", "silent"])
def test_effective_check_refuses_a_silenced_owner_of_forwards(level: str) -> None:
    base = (
        ("controlmaster", "false"), ("clearallforwardings", "no"),
        ("exitonforwardfailure", "yes"), ("remoteforward", "20417 [127.0.0.1]:2"),
    )
    asked = ["-R 20417:127.0.0.1:2"]
    with pytest.raises(ValueError, match="loglevel") as caught:
        check_effective_launch("peer", (*base, ("loglevel", level)), asked)
    assert level not in str(caught.value)
    check_effective_launch("peer", (*base, ("loglevel", "FATAL")), asked)
    check_effective_launch("peer", (*base[:3], ("loglevel", level)), [])
    kept = ForwardingPlan((), forwards=(("remoteforward", "7001 [127.0.0.1]:1"),))
    check_effective_launch(
        "peer", (*base, ("remoteforward", "7001 [127.0.0.1]:1"), ("loglevel", level)),
        asked, plan=kept,
    )
