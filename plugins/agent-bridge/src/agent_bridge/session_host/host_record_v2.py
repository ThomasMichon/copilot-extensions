"""The far-side Session Host v2 fields of a Host index record (design section 11).

A v2 launch is journalled before it runs (I5): the bridge writes a
``protocol_version == 2`` record in ``launching`` state carrying the launch
id, the launch secret, the far-side instance it targets and the venue it
was pinned to, then moves it to ``live`` once the handshake proves the
Host. This module holds the field names, their JSON types, their defaults
and the one validator every reader and writer of such a record shares.

It imports nothing from :mod:`.host_record` or :mod:`.host_index`, which
build on it. A v1 record never carries these fields: :func:`record_wire`
drops them, so a v1 row is byte-identical to the one written before v2
existed, and a reader that does not understand v2 sees an unknown row it
keeps verbatim and fails closed.
"""

from __future__ import annotations

import re
from dataclasses import asdict
from typing import Any

from . import far_side_v2

V2_PROTOCOL = 2
LAUNCHING = "launching"
LIVE = "live"
LAUNCH_STATES = frozenset({LAUNCHING, LIVE})
INSTANCE_SCOPES = frozenset({"", "start", "weak"})

# The JSON type of each v2 field (a ``bool`` is never an ``int``).
V2_FIELD_TYPES: dict[str, tuple[type, ...]] = {
    "launch_id": (str,),
    "launch_secret": (str,),
    "launch_state": (str,),
    "instance": (dict,),
    "instance_scope": (str,),
    "runtime_identity": (dict,),
    "p3_eligible": (bool,),
    "fence_token": (str,),
    "host_start_ticks": (int,),
    "host_sid": (int,),
    "host_generation": (str,),
}

# What a record that is not a v2 launch carries in each v2 field.
V2_DEFAULTS: dict[str, Any] = {
    "launch_id": "",
    "launch_secret": "",
    "launch_state": "",
    "instance": {},
    "instance_scope": "",
    "runtime_identity": {},
    "p3_eligible": False,
    "fence_token": "",
    "host_start_ticks": 0,
    "host_sid": 0,
    "host_generation": "",
}

_HEX32 = re.compile(r"[0-9a-f]{32}")
_HEX64 = re.compile(r"[0-9a-f]{64}")


def _hex(value: object, pattern: re.Pattern[str]) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


def _int_in(value: object, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def is_v2(record: object) -> bool:
    """Whether ``record`` (a :class:`.host_index.HostRecord`) is a v2 launch."""
    version = getattr(record, "protocol_version", None)
    return type(version) is int and version == V2_PROTOCOL


def is_v2_row(row: object) -> bool:
    """Whether a raw index row claims to be a v2 launch (it may still be invalid)."""
    if type(row) is not dict:
        return False
    version = row.get("protocol_version")
    return type(version) is int and version == V2_PROTOCOL


_SSH_TEXT = ("hostname", "user", "identity_file", "proxy_command", "config_file")


def _route(endpoint: object, boundary: object, port: object, state: object) -> bool:
    """Whether ``endpoint`` is the route to the Host a restarted bridge re-forwards.

    It names the venue (``kind`` is the record's boundary), the SSH target
    and the reverse forwards. Its ``remote_port`` is the record's port; a
    ``launching`` record does not know the ports yet and marks both 0, which
    no forward connects to, while a ``live`` one has both.
    """
    if type(endpoint) is not dict:
        return False
    ssh, reverse = endpoint.get("ssh"), endpoint.get("reverse_forwards")
    remote, local = endpoint.get("remote_port"), endpoint.get("local_port")
    if not (
        type(endpoint.get("kind")) is str and endpoint["kind"] == boundary
        and type(reverse) is list and all(type(spec) is str for spec in reverse)
        and _int_in(remote, 0, 65535) and _int_in(local, 0, 65535) and remote == port
        and type(ssh) is dict and type(ssh.get("host_alias")) is str
        and ssh["host_alias"] != ""
        and all(ssh.get(name) is None or type(ssh[name]) is str for name in _SSH_TEXT)
        and (ssh.get("port") is None or _int_in(ssh["port"], 1, 65535))
    ):
        return False
    options = ssh.get("extra_options", {})
    if type(options) is not dict or not all(
        type(key) is str and type(value) is str for key, value in options.items()
    ):
        return False
    return remote == local == 0 if state == LAUNCHING else local != 0


def validate(record: object) -> None:
    """Raise ``ValueError`` (value-free) unless ``record`` is a well-formed v2 launch.

    Every field is type-checked before it is compared or looked up. A
    ``launching`` record has no port or PIDs yet but already carries the
    route to the Host (:func:`_route`), with its ports marked unknown; a
    ``live`` one has the Host's port, PID, generation and the forwarded
    route. The connect nonce is a v1 concept and stays empty, and a v2 Host
    is never on this machine.
    """
    def get(name: str) -> Any:
        return getattr(record, name, None)

    for name, types in V2_FIELD_TYPES.items():
        if type(get(name)) not in types:
            raise ValueError("v2 record field has the wrong type")
    state = get("launch_state")
    ok = (
        is_v2(record)
        and _hex(get("launch_id"), _HEX32) and _hex(get("launch_secret"), _HEX64)
        and state in LAUNCH_STATES and get("instance_scope") in INSTANCE_SCOPES
        and (get("fence_token") == "" or _hex(get("fence_token"), _HEX32))
        and (get("host_generation") == "" or _hex(get("host_generation"), _HEX32))
        and _int_in(get("host_start_ticks"), 0, far_side_v2.MAX_TICKS)
        and _int_in(get("host_sid"), 0, far_side_v2.MAX_PID)
        and _int_in(get("port"), 0, 65535)
        and _int_in(get("host_pid"), 0, far_side_v2.MAX_PID)
        and _int_in(get("child_pid"), 0, far_side_v2.MAX_PID)
        and type(get("nonce")) is str and get("nonce") == ""
        and type(get("boundary")) is str and get("boundary") not in ("", "local")
    )
    if ok and state == LIVE:
        ok = get("port") >= 1 and get("host_pid") >= 2 and get("host_generation") != ""
    ok = ok and _route(get("endpoint"), get("boundary"), get("port"), state)
    if not ok:
        raise ValueError("v2 record is not a well-formed launch")
    try:
        far_side_v2.parse_instance(get("instance"))
    except far_side_v2.FarSideError:
        raise ValueError("v2 record instance is not well formed") from None


def record_wire(record: Any) -> dict[str, Any]:
    """``record`` as its index row: a v1 record without the v2 fields.

    Raises ``ValueError`` for a v1 record carrying any v2 value, which no
    reader could tell from a v2 launch it does not understand.
    """
    row = asdict(record)
    if is_v2(record):
        return row
    for name in V2_DEFAULTS:
        if not is_default(name, row.pop(name)):
            raise ValueError("a v1 Host record carries a v2 field")
    return row


def is_default(name: str, value: object) -> bool:
    """Whether ``value`` is v2 field ``name``'s non-v2 default, type for type."""
    default = V2_DEFAULTS[name]
    return type(value) is type(default) and value == default
