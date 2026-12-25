"""Publish version-slot-owned transport assets for a legacy SSH installation."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol, cast

_BINDING = "agent-ssh-payload"
_SCHEMA = "agent-ssh.legacy-runtime-payload/v1"


class _PayloadIO(Protocol):
    def _read_regular_file_bytes(
        self, path: Path, *, label: str, require_stable_identity: bool,
    ) -> bytes: ...

    def _snapshot_content_sha256(self, path: Path) -> str: ...


def _payload_io() -> _PayloadIO:
    from . import _installation_context

    return cast(_PayloadIO, _installation_context)


def _read_json(path: Path) -> object:
    return json.loads(_payload_io()._read_regular_file_bytes(
        path, label="SSH runtime payload metadata", require_stable_identity=True,
    ))


def _slot(root: Path, prefix: Path) -> Path | None:
    slot = prefix if prefix.name != ".venv" else prefix.parent
    if slot.parent != root / "versions" or prefix.resolve(strict=False) != prefix:
        return None
    return slot


def _record(payload: Path, version: str) -> dict[str, str]:
    manifest = _read_json(payload / "plugin.json")
    if (
        not isinstance(manifest, dict)
        or manifest.get("name") != "agent-ssh"
        or manifest.get("version") != version
    ):
        raise ValueError("SSH payload does not match the selected runtime version")
    return {"schema": _SCHEMA, "slot": version, "digest": _payload_io()._snapshot_content_sha256(payload)}


def resolve(root: Path, prefix: Path) -> Path | None:
    slot = _slot(root, prefix)
    if slot is None:
        return None
    binding = slot / _BINDING
    if not os.path.lexists(binding):
        return None
    payload = binding / "payload"
    try:
        if binding.resolve(strict=True) != binding or payload.resolve(strict=True) != payload:
            raise ValueError("SSH runtime payload binding is redirected")
        if _read_json(binding / "binding.json") != _record(payload, slot.name):
            raise ValueError("SSH runtime payload binding does not match the installed payload")
    except (OSError, ValueError) as error:
        raise RuntimeError(f"cannot resolve the active agent-ssh payload: {error}") from error
    return payload


def publish(root: Path, prefix: Path, source: Path) -> None:
    slot = _slot(root, prefix)
    if slot is None:
        raise ValueError("SSH runtime payload publication requires its selected version slot")
    binding = slot / _BINDING
    inputs = _payload_io()
    with TemporaryDirectory(prefix=".agent-ssh-payload-", dir=slot) as temp:
        stage = Path(temp) / "binding"
        payload = stage / "payload"
        payload.mkdir(parents=True)
        manifest = inputs._read_regular_file_bytes(
            source / "plugin.json", label="SSH plugin manifest", require_stable_identity=True,
        )
        (payload / "plugin.json").write_bytes(manifest)
        origin = source / "transports"
        expected = inputs._snapshot_content_sha256(origin)
        shutil.copytree(origin, payload / "transports", symlinks=True)
        if inputs._snapshot_content_sha256(payload / "transports") != expected:
            raise ValueError("SSH transports changed while being copied")
        record = _record(payload, slot.name)
        previous = resolve(root, prefix)
        if previous is not None:
            if _read_json(binding / "binding.json") != record:
                raise ValueError("Installed SSH payload differs from the selected installation input")
            return
        (stage / "binding.json").write_text(json.dumps(record) + "\n", encoding="utf-8")
        stage.rename(binding)


def main() -> int:
    if len(sys.argv) != 3:
        return 2
    try:
        publish(Path(sys.argv[1]).resolve(strict=True), Path(sys.prefix), Path(sys.argv[2]))
    except (OSError, ValueError, RuntimeError) as error:
        print(f"SSH runtime payload publication failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
