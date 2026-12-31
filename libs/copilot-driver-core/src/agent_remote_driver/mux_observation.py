"""Finite native PSMux observations without executing its cleanup-bearing CLI."""

from __future__ import annotations

from collections.abc import Callable
import contextvars
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import re
import socket
import time
from typing import Any

from agent_remote_driver.mux_observation_types import (
    Observation, ObservationUnavailable, Pane, session_name_limit,
)

CONTRACT = "copilot-driver.mux-observation"
VERSION = 1
_LIMIT = 256 * 1024
_QUERIES = tuple(query.encode("ascii") for query in (
    'list-panes -s -F "P\t#{session_name}\t#{session_id}:#{session_created}'
    '\t#{pane_id}\t#{pane_dead}\t#{pane_active}\t#{pane_current_path}"\n',
    'list-clients -F "C\t#{session_name}"\n',
    'display-message -p "I\t#{session_name}\t#{session_id}:#{session_created}\t#{pane_id}"\n',
))
_PROCESS_QUERIES = (_QUERIES[0].replace(b'\t#{pane_current_path}', b'\t#{pane_pid}\t#{pane_current_path}'), *_QUERIES[1:])


def _data_dir() -> Path:
    override = os.environ.get("PSMUX_DATA_DIR")
    if override is not None:
        if not override or not Path(override).is_absolute():
            raise ValueError("Invalid native data root")
        return Path(override)
    home = os.environ.get("USERPROFILE")
    if not home and os.name == "nt":
        import ctypes

        buffer = ctypes.create_unicode_buffer(32768)
        if getattr(ctypes, "windll").shell32.SHGetFolderPathW(None, 0x28, None, 0, buffer) == 0:
            home = buffer.value
    if not home:
        drive, tail = os.environ.get("HOMEDRIVE", ""), os.environ.get("HOMEPATH", "")
        if drive and tail and Path(drive + tail).is_dir():
            home = drive + tail
    home = home or os.environ.get("HOME")
    if not home or not Path(home).is_absolute():
        raise ValueError("Unavailable native home")
    return Path(home) / ".psmux"


def _read(path: Path) -> bytes:
    with path.open("rb") as stream:
        value = stream.read(4097)
    if not value or len(value) > 4096:
        raise ValueError("Invalid native rendezvous")
    return value


def _namespace(value: str | None = None) -> str:
    if value is None:
        value = os.environ.get("COPILOT_DRIVER_PSMUX_NAMESPACE", "")
    if not isinstance(value, str) or value and not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", value):
        raise ValueError("Invalid native namespace")
    return value


def worktree_launch_data_dir() -> str:
    """Canonical registry of ordinary managed PSMux launches."""
    if _namespace():
        raise ValueError("Host-side worktree launch requires the default PSMux namespace")
    return os.path.normcase(str(_data_dir().resolve()))


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Native observation timed out")
    return remaining


class _ConnectUnavailable(OSError):
    """Loopback TCP connect to a rendezvous port was refused or never accepted."""


def _exchange(port: int, key: str, deadline: float, queries: tuple[bytes, ...] = _QUERIES) -> str:
    scheme = "AU" + "TH "
    output = bytearray()
    # Older providers accept only one command on each authenticated connection.
    for index, query in enumerate(queries):
        request = (scheme + key + "\n").encode("utf-8") + query
        connect_timeout = min(_remaining(deadline), 0.5) if index == 0 else _remaining(deadline)
        try:
            stream = socket.create_connection(("127.0.0.1", port), timeout=connect_timeout)
        except (ConnectionRefusedError, TimeoutError) as exc:
            if index == 0:
                raise _ConnectUnavailable(str(exc)) from exc
            raise
        with stream:
            stream.settimeout(_remaining(deadline))
            stream.sendall(request)
            chunks = bytearray()
            while True:
                stream.settimeout(_remaining(deadline))
                block = stream.recv(min(16384, _LIMIT + 1 - len(output) - len(chunks)))
                if not block:
                    break
                chunks.extend(block)
                if len(output) + len(chunks) > _LIMIT:
                    raise ValueError("Oversized native observation")
        ack, separator, body = chunks.partition(b"\n")
        if not separator or ack.removesuffix(b"\r") != b"OK":
            raise ValueError("Native authentication was not confirmed")
        output.extend(body)
    return output.decode("utf-8").replace("\r\n", "\n")


def _parse(body: str, session: str, *, with_pid: bool = False) -> Observation:
    panes: list[Pane] = []
    identities: set[str] = set()
    clients = 0
    complete = False
    current_pane = ""
    for line in body.splitlines():
        if not line:
            continue
        fields = line.split("\t")
        if complete or len(fields) < 2 or fields[1] != session:
            raise ValueError("Unconfirmed native session")
        if fields[0] == "C" and len(fields) == 2:
            clients += 1
            continue
        if len(fields) < 3 or not re.fullmatch(r"\$[0-9]+:[0-9]+", fields[2]):
            raise ValueError("Unconfirmed native session")
        identities.add(fields[2])
        if fields[0] == "I" and len(fields) == 4 and re.fullmatch(r"%[0-9]+", fields[3]):
            complete = True
            current_pane = fields[3]
        elif (
            fields[0] == "P" and len(fields) == (8 if with_pid else 7)
            and re.fullmatch(r"%[0-9]+", fields[3])
            and fields[4] in {"0", "1"} and fields[5] in {"0", "1"}
        ):
            raw_pid = fields[6] if with_pid else ""
            pid = int(raw_pid) if re.fullmatch(r"[1-9][0-9]{0,9}", raw_pid) else None
            panes.append(Pane(fields[3], fields[4] == "1", fields[5] == "1", fields[-1], pid))
        else:
            raise ValueError("Malformed native observation")
    pane_ids = {p.pane_id for p in panes}
    if not complete or current_pane not in pane_ids or len(identities) != 1 or len(pane_ids) != len(panes):
        raise ValueError("Unconfirmed native session identity")
    # pane_active is window-local; the final identity identifies the current pane.
    return Observation(
        "present", incarnation=identities.pop(), clients=clients,
        panes=tuple(replace(p, active=p.pane_id == current_pane) for p in panes),
    )


def _settled_inventory(root: Path, deadline: float) -> dict[str, tuple[str, int]]:
    from agent_remote_driver import mux_inventory

    while True:
        try:
            return mux_inventory.observe_registrations(timeout=_remaining(deadline), data_dir=root)
        except ObservationUnavailable:
            # Warm/cold servers publish several rendezvous files before readiness.
            time.sleep(min(0.05, _remaining(deadline)))


def observe_psmux(
    session: str, *, timeout: float = 1.0, data_dir: Path | None = None,
    namespace: str | None = None, expected_incarnation: str | None = None,
    _inventory: Callable[[], dict[str, tuple[str, int]]] | None = None,
    with_pid: bool = False,
) -> Observation:
    """Read native rendezvous hints, then require an authenticated live response.

    Missing rendezvous needs complete native coverage before absence is known.
    A stale endpoint, denied read, timeout or protocol mismatch is unknown.
    No observation deletes, reconstructs or refreshes the provider's files.
    An explicit namespace selects the creation transport without changing the
    process-wide default used by independent observers.
    A pinned observation requires an explicit root and namespace. Missing
    rendezvous is unknown in that scope; it never consults host inventory.
    Matching a mux incarnation is not proof of an agent route.
    """
    if (
        not isinstance(session, str)
        or not session or len(session) > session_name_limit(session) or session.startswith(".")
        or any(
            not (char.isalnum() or char in "_-." or (
                ord(char) > 127 and char.isprintable() and not char.isspace()
            ))
            for char in session
        )
        or session.endswith(".") or not 0 < timeout <= 5
    ):
        return Observation("unsupported", "unsupported-target")
    if expected_incarnation is not None and (
        data_dir is None or not data_dir.is_absolute() or namespace is None
        or not isinstance(expected_incarnation, str)
        or not re.fullmatch(r"\$[0-9]{1,20}:[0-9]{1,20}", expected_incarnation)
    ):
        return Observation("unsupported", "invalid-pin")
    deadline = time.monotonic() + timeout
    try:
        root = data_dir if data_dir is not None else _data_dir()
        namespace = _namespace(namespace)
        base = namespace + "__" + session if namespace else session
        paths = {ext: root / (base + "." + ext) for ext in ("port", "key", "sid", "pid")}
        try:
            port_raw = _read(paths["port"])
        except FileNotFoundError:
            if expected_incarnation is not None or with_pid:
                return Observation("unknown", "missing-rendezvous")
            inventory = (
                _inventory() if _inventory is not None
                else _settled_inventory(root, deadline)
            )
            return (
                Observation("absent") if base not in inventory
                else Observation("unknown", "missing-rendezvous")
            )
        key_raw = _read(paths["key"])
        port_text = port_raw.decode("ascii").strip()
        key = key_raw.decode("utf-8").strip()
        if not port_text.isdecimal() or not 0 < int(port_text) < 65536:
            raise ValueError("Invalid native port")
        if not key or any(c in key for c in "\r\n\0"):
            raise ValueError("Invalid native authentication")
        try:
            if with_pid:
                result = _parse(_exchange(int(port_text), key, deadline, _PROCESS_QUERIES), session, with_pid=True)
            else:
                result = _parse(_exchange(int(port_text), key, deadline), session)
        except _ConnectUnavailable:
            if expected_incarnation is not None or with_pid:
                return Observation("unknown", "native-query-unavailable")
            inventory = (
                _inventory() if _inventory is not None
                else _settled_inventory(root, deadline)
            )
            return (
                Observation("absent") if base not in inventory
                else Observation("unknown", "native-query-unavailable")
            )
        if _read(paths["port"]) != port_raw or _read(paths["key"]) != key_raw:
            return Observation("unknown", "changed-rendezvous")
        if expected_incarnation is not None and result.incarnation != expected_incarnation:
            return Observation("unknown", "different-incarnation")
        return result
    except (OSError, ValueError, UnicodeError, ObservationUnavailable):
        return Observation("unknown", "native-query-unavailable")


_LAST_INVENTORY_ERROR: contextvars.ContextVar[str] = contextvars.ContextVar(
    "mux_last_inventory_error", default="",
)
_LAST_INVENTORY_ERRORS: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "mux_last_inventory_errors", default=None,
)


def last_inventory_error() -> str:
    """Return the most recent native inventory error recorded by observe_psmux_many."""
    return _LAST_INVENTORY_ERROR.get()


def last_inventory_errors() -> dict[str, str]:
    """Return per-session inventory errors for rows that hit a failed inventory scan."""
    return dict(_LAST_INVENTORY_ERRORS.get() or {})


def observe_psmux_many(
    sessions: list[str], *, timeout: float = 1.0, with_pid: bool = False,
) -> dict[str, Observation]:
    """Share one finite budget across a listing, including unresponsive rows."""
    _LAST_INVENTORY_ERROR.set("")
    _LAST_INVENTORY_ERRORS.set(None)
    deadline = time.monotonic() + timeout
    from concurrent.futures import ThreadPoolExecutor
    import threading

    lock = threading.Lock()
    snapshot: list[dict[str, tuple[str, int]] | None] = []
    snapshot_error: list[str] = []
    failed_sessions: dict[str, str] = {}

    def _load_inventory() -> dict[str, tuple[str, int]] | None:
        from agent_remote_driver import mux_inventory

        retry_until = min(deadline, time.monotonic() + 0.3)
        try:
            return mux_inventory.observe_registrations(
                timeout=_remaining(deadline), data_dir=_data_dir(),
            )
        except ObservationUnavailable as exc:
            last_error = str(exc)
        except (OSError, ValueError, TimeoutError) as exc:
            snapshot_error.append(str(exc))
            return None

        for _ in range(2):
            now = time.monotonic()
            if now >= retry_until:
                break
            time.sleep(min(0.05, retry_until - now))
            retry_budget = retry_until - time.monotonic()
            if retry_budget <= 0:
                break
            try:
                remaining = _remaining(deadline)
                return mux_inventory.observe_registrations(
                    timeout=min(remaining, retry_budget), data_dir=_data_dir(),
                )
            except ObservationUnavailable as exc:
                last_error = str(exc)
            except (OSError, ValueError, TimeoutError) as exc:
                last_error = str(exc)
                break
        snapshot_error.append(last_error)
        return None

    def inventory_for(session: str) -> dict[str, tuple[str, int]]:
        with lock:
            if not snapshot:
                snapshot.append(_load_inventory())
            known = snapshot[0]
            if known is None:
                detail = snapshot_error[0] if snapshot_error else "Native coverage unavailable"
                failed_sessions[session] = detail
                raise ObservationUnavailable(detail)
            return known

    def observe(session: str) -> Observation:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return Observation("unknown", "listing-budget")
        if with_pid:
            return observe_psmux(session, timeout=min(remaining, 5), with_pid=True)

        def session_inventory() -> dict[str, tuple[str, int]]:
            return inventory_for(session)

        observed = observe_psmux(session, timeout=min(remaining, 5), _inventory=session_inventory)
        if observed.status == "absent" and not _namespace():
            if any(name == session for name, _clients in session_inventory().values()):
                return Observation("unknown", "other-namespace")
        return observed

    names = list(dict.fromkeys(sessions))
    if not names:
        return {}
    with ThreadPoolExecutor(max_workers=min(8, len(names))) as pool:
        results = dict(zip(names, pool.map(observe, names)))
    if snapshot_error:
        _LAST_INVENTORY_ERROR.set(snapshot_error[0])
    if failed_sessions:
        _LAST_INVENTORY_ERRORS.set(dict(failed_sessions))
    return results


def list_psmux(*, timeout: float = 5.0) -> dict[str, Observation] | None:
    """List membership and real client counts; use point reads for pane details."""
    deadline = time.monotonic() + max(0.1, min(timeout, 5.0))
    try:
        root = _data_dir()
        namespace = _namespace()
        prefix = namespace + "__" if namespace else ""
        from agent_remote_driver import mux_inventory

        inventory = mux_inventory.observe_memberships(timeout=_remaining(deadline), data_dir=root)
        return {
            name: Observation("present", clients=clients, incarnation=incarnation)
            for base, (name, clients, incarnation) in inventory.items()
            if base == prefix + name
        }
    except (OSError, ValueError, ObservationUnavailable):
        return None


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate observation property")
        value[key] = item
    return value


def main(argv: list[str] | None = None) -> int:
    import sys

    arguments = sys.argv[1:] if argv is None else argv
    describe = arguments == ["--describe-contract"]
    if arguments != ["--observe"] and not describe:
        import argparse

        parser = argparse.ArgumentParser(description=__doc__)
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument("--describe-contract", action="store_true")
        mode.add_argument("--observe", action="store_true")
        describe = parser.parse_args(arguments).describe_contract
    if describe:
        print(json.dumps({
            "contract": CONTRACT, "version": VERSION,
            "operations": ["psmux-observe", "psmux-observe-pinned"],
            "python": str(Path(sys.executable).absolute()),
            "entrypoint": str(Path(__file__).resolve()),
        }))
        return 0
    scope: dict[str, str] = {}
    try:
        raw = sys.stdin.read(4097)
        if len(raw) > 4096:
            raise ValueError("Oversized request")
        request = json.loads(raw, object_pairs_hook=_unique_object)
        if not isinstance(request, dict):
            raise ValueError("Invalid observation request")
        pinned = set(request) == {"version", "session", "expected_incarnation"}
        if not pinned and set(request) != {"version", "session"}:
            raise ValueError("Invalid observation request")
        if type(request["version"]) is not int or request["version"] != VERSION:
            raise ValueError("Unsupported observation request")
        if pinned:
            root = os.environ.get("PSMUX_DATA_DIR")
            namespace = os.environ.get("COPILOT_DRIVER_PSMUX_NAMESPACE")
            if not root or namespace is None or not isinstance(request["expected_incarnation"], str):
                raise ValueError("Pinned observations require explicit scope and identity")
            result = observe_psmux(
                request["session"], data_dir=Path(root), namespace=namespace,
                expected_incarnation=request["expected_incarnation"],
            )
            if result.status != "unsupported":
                scope = {"operation": "psmux-observe-pinned", "session": request["session"],
                         "namespace": namespace, "expected_incarnation": request["expected_incarnation"]}
        else:
            result = observe_psmux(request["session"])
    except (ValueError, TypeError):
        result = Observation("unsupported", "invalid-request")
    payload: dict[str, Any] = (
        {"status": result.status, "reason": result.reason, "incarnation": result.incarnation}
        if scope else asdict(result)
    )
    if not scope:
        for pane in payload["panes"]:
            pane.pop("pid", None)
    print(json.dumps({"contract": CONTRACT, "version": VERSION, **scope, **payload}))
    return 0 if result.status in {"present", "absent"} else 3


if __name__ == "__main__":
    raise SystemExit(main())
