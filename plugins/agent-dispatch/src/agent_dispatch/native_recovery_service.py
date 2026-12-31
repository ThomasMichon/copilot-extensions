"""Serve only owner-fenced recovery requests inside a native coordinator."""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from zdd.native_passive import _private_directory
from zdd.native_passive_unit import NativePreparationError
from zdd.private_protocol import Deadline, PrivateIPCError, Refusal
from zdd.private_unix import UnixListener
from zdd.routing import Endpoint

from .native_coordinator_handback import NativeCoordinatorBinding
from .queue_writer_epoch import WriterEpochRefused

log = logging.getLogger("agent-dispatch.native-recovery")


def recovery_address(root: Path, endpoint: Endpoint) -> Path:
    if (
        type(endpoint.pid) is not int or endpoint.pid <= 0 or not endpoint.process_start_time
        or re.fullmatch(r"[0-9]{1,24}", endpoint.process_start_time) is None
    ):
        raise NativePreparationError("native recovery address requires the exact process identity")
    return root / ".native-recovery" / f"r{endpoint.pid}-{endpoint.process_start_time}.sock"


@contextmanager
def serve_recovery_listener(
    root: Path, endpoint: Endpoint, binding: NativeCoordinatorBinding,
) -> Iterator[Path]:
    """Keep the per-process private control reachable until the native server exits."""
    address = recovery_address(root, endpoint)
    _private_directory(root, private=False)
    try:
        address.parent.mkdir(mode=0o700)
    except FileExistsError:
        pass
    _private_directory(address.parent, private=True)
    stopped = threading.Event()
    with closing(UnixListener(address)) as listener:
        def listen() -> None:
            while not stopped.is_set():
                try:
                    accepted = listener.accept(Deadline(3, cancelled=stopped))
                except PrivateIPCError as error:
                    if error.reason is Refusal.CANCELLED:
                        return
                    if error.reason is not Refusal.DEADLINE:
                        log.debug("native recovery peer refused: %s", error.reason.value)
                    continue
                with closing(accepted) as channel:
                    try:
                        binding.serve_recovery_request(owner_channel=channel, deadline=Deadline(8, cancelled=stopped))
                    except (OSError, PrivateIPCError, RuntimeError, ValueError, WriterEpochRefused) as error:
                        log.debug("native recovery request refused: %s", type(error).__name__)

        worker = threading.Thread(target=listen, name="dispatch-native-recovery", daemon=True)
        worker.start()
        try:
            yield address
        finally:
            stopped.set()
            worker.join()
