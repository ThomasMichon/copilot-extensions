"""Restart-time validation of recorded mesh SSH Session Host endpoints.

The host index stores endpoints unvalidated, so every consumer that rebuilds
a connection, forward or stop from an indexed mesh SSH record first passes it
through :func:`checked_mesh_endpoint`. A record is mesh SSH when *either* its
boundary or its endpoint ``kind`` says so (:func:`is_mesh_ssh`), so altering
one marker never bypasses the check. A malformed endpoint, or markers that
disagree, raises :class:`.SshEndpointError`, which callers treat as an
inconclusive Host: the record and target ownership are kept and nothing is
forwarded, launched or stopped from it. The index and inventory readers also
refuse a stored row whose markers disagree (:func:`.mesh_markers_disagree`),
so a local reader never dials or signals a far-side Host's ports and pids.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .ssh_destination import (
    SshEndpointError,
    checked_pin_options,
    checked_profile_name,
    profile_alias,
    recorded_destination,
)
from .ssh_probe import checked_remote_path
from .ssh_transport import relay_spec_port
from .unchained import raise_unchained


def _malformed_field(name: str) -> SshEndpointError:
    return SshEndpointError(f"the mesh SSH endpoint field {name} is malformed")


def _port_field(value: object, name: str, *, lowest: int = 1) -> int:
    if type(value) is not int or not lowest <= value <= 65535:
        raise _malformed_field(name)
    return value


def validate_mesh_endpoint(endpoint: object) -> dict[str, Any]:
    """A checked copy of a well-formed mesh SSH endpoint.

    The host index stores endpoints unvalidated, so every restart-time consumer
    checks the shape :func:`.endpoints.endpoint_from_ssh_config` writes before using it.
    Raises :class:`SshEndpointError` (a ``ValueError`` and an inconclusive
    ``ConnectionError``) naming the first unusable field, never its value; a
    caller treats that as an inconclusive Host, never as a dead one.

    The SSH target is only the recorded profile alias
    (:func:`.profile_alias`): the checked copy carries no login user, port or
    config file, so every forward, relay and stop rebuilt from it runs
    ``ssh ... <alias>``. A record written before the login user was pinned
    carries ``ssh.user`` (and possibly ``ssh.port``); each must equal the
    recorded destination's value and is then dropped (see
    :func:`.checked_profile_name`).

    The recorded ``ssh_destination`` is the single source of the machine. The
    serialized ``ssh.extra_options`` pins duplicate it, so they must be
    exactly the pin map it derives (see :func:`.checked_pin_options`), and the
    checked copy carries the derived pins: every forward, relay and stop
    rebuilt from it targets the recorded destination and login user, never a
    stored copy.
    """
    if not isinstance(endpoint, Mapping) or endpoint.get("kind") != "ssh":
        raise SshEndpointError("mesh SSH Session Host record has no ssh endpoint")
    _port_field(endpoint.get("remote_port"), "remote_port")
    # A recovered record carries local_port 0 until its forward is established.
    _port_field(endpoint.get("local_port"), "local_port", lowest=0)
    remote_dir = endpoint.get("remote_dir")
    try:
        if checked_remote_path(remote_dir) != remote_dir:
            raise ValueError
    except ValueError:
        raise_unchained(_malformed_field("remote_dir"))
    mesh_host = endpoint.get("mesh_host")
    if mesh_host is not None and not profile_alias(mesh_host):
        raise _malformed_field("mesh_host")
    forwards = endpoint.get("reverse_forwards")
    if forwards is not None and (
        not isinstance(forwards, list)
        or any(relay_spec_port(spec) is None for spec in forwards)
    ):
        raise _malformed_field("reverse_forwards")
    # Every mesh launch records its pinned destination; without it nothing
    # would hold a reattached forward or a stop to the original machine.
    destination = recorded_destination(endpoint.get("ssh_destination"))
    ssh = endpoint.get("ssh")
    if not isinstance(ssh, Mapping):
        raise _malformed_field("ssh")
    alias = checked_profile_name(ssh, destination)
    checked_ssh = {
        **ssh, "host_alias": alias, "user": None, "port": None, "config_file": None,
        "extra_options": checked_pin_options(ssh.get("extra_options"), destination),
    }
    return {**endpoint, "ssh": checked_ssh}


def is_mesh_ssh(boundary: object, endpoint: object) -> bool:
    """Whether a recorded Host is mesh SSH by either of its two markers.

    Every consumer that chooses checked endpoint fields or value-free
    diagnostics uses this one classification, so a record whose boundary and
    endpoint ``kind`` disagree is never treated as non-mesh by one path.
    """
    return boundary == "ssh" or (isinstance(endpoint, Mapping) and endpoint.get("kind") == "ssh")


_BOUNDARY_LABELS = frozenset({"local", "codespace", "container"})


def boundary_label(boundary: object, endpoint: object) -> str:
    """A closed-vocabulary name for a recorded boundary, safe for diagnostics.

    The index checks only that a boundary is a string, so a mesh record (by
    either marker) is named ``ssh`` and any boundary outside the known set is
    ``unrecognized``; the recorded value itself is never logged.
    """
    if is_mesh_ssh(boundary, endpoint):
        return "ssh"
    return boundary if isinstance(boundary, str) and boundary in _BOUNDARY_LABELS else "unrecognized"


def checked_mesh_endpoint(boundary: object, endpoint: object) -> dict[str, Any]:
    """The checked endpoint of a record :func:`is_mesh_ssh` classifies as mesh.

    A mesh launch records the same marker twice (``boundary`` and the
    endpoint's ``kind``), and the boundary also selects other recovery
    behavior, so a record whose markers disagree is not one the bridge wrote:
    it raises :class:`.SshEndpointError` (inconclusive) like a malformed
    endpoint, never naming either value.
    """
    if boundary != "ssh":
        raise SshEndpointError("the mesh SSH Session Host record's boundary and endpoint disagree")
    return validate_mesh_endpoint(endpoint)
