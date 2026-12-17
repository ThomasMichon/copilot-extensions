"""Read-only admission of the current backend, independent of keeper generation."""

from __future__ import annotations

import asyncio
import hmac
import json
import math
from pathlib import Path
from typing import Any, cast

from . import execution_context, incoming, ipc, sockio
from .checkpoint import Binding
from .custody_contract import CONTRACT, MAX_SEQUENCE, supports, supports_trace_binding
from .custody_wire import MAX_FRAME
from .request_context import capture_context, supports_context


def selection_signature(
    root: str | Path, handle: str | Path,
) -> tuple[str, tuple[int, int, int] | None]:
    """Observe the selected slot and publication identity without contacting it."""
    with (Path(root) / "current-version").open("r", encoding="utf-8-sig") as stream:
        generation = stream.read(1025).strip()
    if not generation or len(generation) > 1024:
        raise ValueError("backend selection is invalid")
    path = Path(handle) if ipc._HAS_AF_UNIX else ipc._endpoint_path(handle)
    try:
        info = path.lstat()
        endpoint: tuple[int, int, int] | None = (info.st_ino, info.st_mtime_ns, info.st_size)
    except FileNotFoundError:
        endpoint = None
    return generation, endpoint


class BackendConnector:
    """Connect only to a selected, authenticated backend in a known installation.

    The installation root comes from adoption admission, not keeper metadata or
    an untrusted readiness reply. This connector never launches or repairs hosts.
    """

    def __init__(
        self, handle: str | Path, bridge: str, runtime_root: str | Path,
        cfg: Any, *, timeout: float = 10,
    ) -> None:
        root = Path(runtime_root)
        if not root.is_absolute() or not root.is_dir():
            raise ValueError("backend installation root must be an existing absolute directory")
        if (
            not isinstance(bridge, str) or not bridge
            or type(timeout) not in (int, float)
            or not math.isfinite(timeout) or not 0 < timeout <= 60
        ):
            raise ValueError("backend connector requires a bridge and bounded timeout")
        self.handle = sockio.absolute_handle(handle)
        self.bridge, self.root, self.cfg = bridge, root.resolve(), cfg
        self.timeout = timeout
        self.generation: str | None = None
        self.signature: tuple[str, tuple[int, int, int] | None] | None = None
        self.checkpoint_trace_bookkeeping = 0
        self.context = capture_context(bridge)
        self._binding: Any = cast(Any, Binding).issue()
        self._identity: str = self._binding.identity(cfg)

    def _context(self) -> None:
        if not hmac.compare_digest(self._binding.identity(self.cfg), self._identity):
            raise execution_context.SharingUnavailable("custody caller execution context changed")

    def _selected(self, reply: dict[str, Any]) -> str:
        from .cutover import _require_selected
        from .source_serving import installation_matches

        generation = reply.get("version")
        if (
            reply.get("ok") is not True or reply.get("pong") is not True
            or not isinstance(generation, str) or not generation
            or not installation_matches(reply, self.root)
            or not incoming.supports(reply.get("fresh_admission"))
            or not supports(reply.get("custody_backend"))
            or not supports_context(reply)
            or reply.get("ready") is not True or reply.get("draining") is not False
        ):
            raise incoming.AdmissionRefused("current custody backend did not qualify")
        _require_selected((generation, None, self.root))
        return generation

    @staticmethod
    async def _exchange(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
        token: str | None, request: dict[str, Any],
    ) -> dict[str, Any]:
        if token is not None:
            request = {**request, "token": token}
        writer.write((json.dumps(request, allow_nan=False) + "\n").encode())
        await writer.drain()
        line = await reader.readline()
        if not line or len(line) > MAX_FRAME or not line.endswith(b"\n"):
            raise incoming.AdmissionRefused("backend admission reply is missing or oversized")
        reply = json.loads(line)
        if not isinstance(reply, dict):
            raise incoming.AdmissionRefused("backend admission reply must be an object")
        return reply

    async def __call__(self, epoch: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Return owned streams after admission; no application has been accepted."""
        if type(epoch) is not int or not 0 < epoch <= MAX_SEQUENCE:
            raise ValueError("backend attachment requires a positive integer epoch")
        self._context()
        return await asyncio.wait_for(self._connect(epoch), self.timeout)

    async def _connect(self, epoch: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        signature = selection_signature(self.root, self.handle)
        reader, writer, token = await ipc._connect(self.handle, limit=MAX_FRAME)
        try:
            if not ipc._HAS_AF_UNIX and (not isinstance(token, str) or not token):
                raise incoming.AdmissionRefused("backend endpoint authentication is missing")
            reply = await self._exchange(reader, writer, token, {"op": "ping"})
            generation = self._selected(reply)
            fields = execution_context.fields_for_peer(self.cfg, reply)
            self._context()
            ack = await self._exchange(
                reader, writer, token,
                {"op": "backend", "bridge": self.bridge, "epoch": epoch,
                 "contract": CONTRACT, "generation": generation, "runtime_root": str(self.root),
                 "configuration_context": self.context, **fields},
            )
            from .source_serving import installation_matches

            if (
                ack.get("ok") is not True or not supports(ack.get("contract"))
                or ack.get("generation") != generation
                or not installation_matches(ack, self.root)
                or type(ack.get("epoch")) is not int or ack["epoch"] != epoch
            ):
                raise incoming.AdmissionRefused("backend attachment admission was not confirmed")
            self._context()
            from .cutover import _require_selected

            _require_selected((generation, None, self.root))
            if (
                signature[0] != generation
                or selection_signature(self.root, self.handle) != signature
            ):
                raise incoming.AdmissionRefused("backend publication changed during admission")
            self.generation = generation
            self.signature = signature
            self.checkpoint_trace_bookkeeping = int(
                supports_trace_binding(reply.get("custody_backend"))
                and supports_trace_binding(ack.get("contract"))
            )
            return reader, writer
        except BaseException:
            await ipc.aclose_writer(writer)
            raise
