"""JSON-line request framing for the resident monitor control plane."""

from __future__ import annotations

import json
import secrets
import select
import socketserver
import sys
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from .status_monitor_cutover import ControlServer, _ControlServer

from . import fleet_mirror as fleet_mirror_mod
from . import fleet_mirror_transport as fleet_mirror_tx
from . import owner_observation_transport as observations
from . import owner_observation_contract as observation_contract
from . import status_monitor_recovery_contract as guarded_recovery
from . import terminal_control as terminal_ctrl


def handle_control_request(
    handler: socketserver.StreamRequestHandler, *,
    read_timeout_s: float, receipt_action: str, frame_bytes: int,
    unique_object: Callable[[list[tuple[str, Any]]], dict[str, Any]],
) -> None:
    """Handle one authenticated request using the server owner's dispatchers."""
    current_read = None
    action = None
    owner: ControlServer | None = None
    try:
        server = cast("_ControlServer", handler.server)
        handler.request.settimeout(read_timeout_s)
        raw = handler.rfile.readline(256 * 1024)
        request = json.loads(raw.decode("utf-8"))
        if (
            not isinstance(request, dict)
            or not secrets.compare_digest(
                str(request.get("token") or ""), server.token
            )
        ):
            return
        action = str(request.get("action") or "health")
        if action == "configuration-owner-read":
            from .configuration_resident import FRAME_BYTES

            if (
                len(raw) > FRAME_BYTES or not raw.endswith(b"\n")
                or set(request) != {"version", "token", "action", "payload"}
                or type(request.get("version")) is not int or request["version"] != 1
                or not isinstance(request.get("payload"), dict)
            ):
                handler.wfile.write(
                    b'{"version":1,"result":{"contract_version":1,"status":"unavailable"}}\n'
                )
                return
            request = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
        if action in observations.ACTIONS:
            try:
                request = observations.decode_request(raw, action)
            except observation_contract.ObservationError as error:
                result = observation_contract.error(error.code, str(error))
                handler.wfile.write(
                    observations.encode_frame(result) if action == observations.FEED_ACTION
                    else observations.encode_result(result)
                )
                return
        if action in fleet_mirror_tx.ACTIONS:
            try:
                request = fleet_mirror_tx.decode_request(raw, action)
            except fleet_mirror_mod.FleetMirrorError as exc:
                err = fleet_mirror_tx.error_envelope(exc.code, str(exc))
                handler.wfile.write(
                    fleet_mirror_tx.encode_frame({"type": "error", **err})
                    if action == fleet_mirror_tx.FEED_ACTION
                    else fleet_mirror_tx.encode_result(err)
                )
                return
        if action in terminal_ctrl.ACTIONS:
            try:
                request = terminal_ctrl.decode_request(raw, action)
            except terminal_ctrl.TerminalControlError as exc:
                handler.wfile.write(
                    terminal_ctrl.encode_result(terminal_ctrl.error_envelope(exc.code, str(exc)))
                )
                return
        if action in {"agenda-read", "agenda-publish", "agenda-feed"}:
            from . import agenda_contract

            try:
                request = agenda_contract.decode(raw)
                agenda_contract.exact(request, {"version", "token", "action", "payload"})
                if not raw.endswith(b"\n") or (
                    type(request["version"]) is not int or request["version"] != 1
                ):
                    raise agenda_contract.AgendaError("invalid agenda control frame")
            except agenda_contract.AgendaError as exc:
                agenda_error = agenda_contract.failure(
                    exc.code, str(exc),
                    version=agenda_contract.error_version(request.get("payload")),
                )
                reply: dict[str, Any] = {"type": "error", **agenda_error} if action == "agenda-feed" else {
                    "version": 1, "result": agenda_error,
                }
                handler.wfile.write(agenda_contract.encode(reply).encode("utf-8") + b"\n")
                return
        if action == receipt_action and (
            len(raw) > frame_bytes or not raw.endswith(b"\n")
            or set(request) != {"version", "token", "action", "payload"}
            or type(request.get("version")) is not int or request["version"] != 1
        ):
            handler.wfile.write(b'{"version":1,"result":{"contractVersion":1,'
                                b'"status":"unavailable","reason":"invalid-frame",'
                                b'"replayed":false,"subject":null,"owner":null}}\n')
            return
        if action == receipt_action:
            request = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
        if action == guarded_recovery.ACTION:
            request = guarded_recovery.decode_request(raw)
        payload = request.get("payload")
        if not isinstance(payload, dict):
            payload = {}
        owner = server.owner
        if action in {"worktrees-read", "repos-map-read", "picker-bootstrap", "configuration-owner-read",
                      "agenda-read", "agenda-publish"} | observations.POINT_ACTIONS | fleet_mirror_tx.POINT_ACTIONS | terminal_ctrl.POINT_ACTIONS:
            current_read = "worktrees-read" if action == "picker-bootstrap" else action
            owner._on_current_read_started(current_read)
        if owner.stream_handle is not None and action in {
            "worktrees-feed", "agenda-feed", observations.FEED_ACTION, fleet_mirror_tx.FEED_ACTION,
        }:
            def disconnected() -> bool:
                readable, _, _ = select.select([handler.request], [], [], 0)
                return bool(readable)

            frames = owner.stream_handle(action, payload, disconnected)
            try:
                for frame in frames:
                    if action == observations.FEED_ACTION:
                        try:
                            encoded = observations.encode_frame(frame)
                        except observation_contract.ObservationError as error:
                            handler.wfile.write(observations.encode_frame(
                                observation_contract.error("invalid-response", str(error))
                            ))
                            return
                    elif action == "agenda-feed":
                        from .agenda_contract import encode

                        encoded = encode(frame).encode("utf-8") + b"\n"
                    else:
                        encoded = json.dumps(
                            frame, separators=(",", ":"), ensure_ascii=False,
                        ).encode("utf-8") + b"\n"
                    handler.wfile.write(
                        encoded
                    )
                    handler.wfile.flush()
            finally:
                frames.close()
            return
        result = owner.handle(action, payload)
        if action in observations.POINT_ACTIONS:
            try:
                encoded = observations.encode_result(result)
            except observation_contract.ObservationError as error:
                encoded = observations.encode_result(
                    observation_contract.error("invalid-response", str(error))
                )
            handler.wfile.write(encoded)
            return
        if not isinstance(result, dict):
            result = {}
        encoded = json.dumps(
            {"version": 1, "result": result}, separators=(",", ":"), ensure_ascii=False,
        ).encode("utf-8") + b"\n"
        if action == receipt_action and len(encoded) > frame_bytes:
            encoded = (b'{"version":1,"result":{"contractVersion":1,'
                       b'"status":"unknown","reason":"response-too-large",'
                       b'"replayed":false,"subject":null,"owner":null}}\n')
        handler.wfile.write(encoded)
    except guarded_recovery.RecoveryUnavailable as exc:
        handler.wfile.write(guarded_recovery.encode_result(guarded_recovery.refused(str(exc))))
    except Exception as exc:
        if action == guarded_recovery.ACTION:
            print(f"guarded-undrain receiver failed: {type(exc).__name__}", file=sys.stderr)
            handler.wfile.write(guarded_recovery.encode_result(guarded_recovery.refused("receiver-error")))
        return
    finally:
        if current_read and owner is not None:
            owner._on_current_read_finished(current_read)
