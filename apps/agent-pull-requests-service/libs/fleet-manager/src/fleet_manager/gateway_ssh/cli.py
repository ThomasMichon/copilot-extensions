"""One-shot offline public transition consumer, not an authentication server."""

from __future__ import annotations

import argparse
import sys
from typing import Any

from .enrollment import Enrollment, MemoryState, Principal
from .protocol import MAX_BYTES, Refused, decode, encode, fields


def evaluate(value: Any) -> dict[str, Any]:
    checked = fields(value, ("mode", "state", "authorities", "principal", "capability", "payload"))
    if checked["mode"] != "offline-transition":
        raise Refused("offline-mode-required")
    authorities = fields(checked["authorities"], ("request_public_key", "recovery_public_key"))
    principal = fields(checked["principal"], ("role", "fingerprint", "machine"))
    owner = MemoryState(checked["state"])
    api = Enrollment(
        owner,
        request_public_key=authorities["request_public_key"],
        recovery_public_key=authorities["recovery_public_key"],
    )
    result = api.call(
        checked["capability"],
        checked["payload"],
        Principal(
            role=principal["role"],
            fingerprint=principal["fingerprint"],
            machine=principal["machine"],
        ),
    )
    return {
        "mode": "offline-transition",
        "result": result,
        "state": owner.snapshot(),
        "ready": False,
        "effects": "none",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="gateway-ssh",
        description="One-shot offline Gateway SSH public transition consumer; no live effects.",
    )
    parser.parse_args(argv)
    try:
        data = sys.stdin.buffer.read(MAX_BYTES + 1)
        result = evaluate(decode(data))
        sys.stdout.buffer.write(encode(result) + b"\n")
        return 0
    except (Refused, TypeError):
        sys.stdout.buffer.write(b'{"error":"public-protocol-refused","ready":false}\n')
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
