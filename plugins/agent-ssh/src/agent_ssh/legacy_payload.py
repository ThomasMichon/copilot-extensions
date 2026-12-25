"""Publish version-slot-owned transport assets for a legacy SSH installation."""

from __future__ import annotations

import json
import os
import shutil
import sys
from collections.abc import Callable
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol, cast

_BINDING = "agent-ssh-payload"
_SCHEMA = "agent-ssh.legacy-runtime-payload/v1"
_MAX_INPUT_BYTES = 64 * 1024


class _PayloadIO(Protocol):
    def _read_regular_file(
        self, path: Path, *, label: str, require_stable_identity: bool,
        consume_chunk: Callable[[bytes], None],
    ) -> tuple[bytes, os.stat_result]: ...

    def _snapshot_content_sha256(self, path: Path) -> str: ...


def _payload_io() -> _PayloadIO:
    from . import _installation_context

    return cast(_PayloadIO, _installation_context)


def _read_input(path: Path) -> bytes:
    data = bytearray()

    def consume(chunk: bytes) -> None:
        if len(data) + len(chunk) > _MAX_INPUT_BYTES:
            raise ValueError("SSH runtime payload input exceeds its size limit")
        data.extend(chunk)

    _payload_io()._read_regular_file(
        path, label="SSH runtime payload input", require_stable_identity=True, consume_chunk=consume,
    )
    return bytes(data)


def _slot(root: Path, prefix: Path) -> Path | None:
    slot = prefix if prefix.name != ".venv" else prefix.parent
    if slot.parent != root / "versions" or prefix.resolve(strict=False) != prefix:
        return None
    return slot


def _manifest_matches(data: bytes, version: str) -> bool:
    manifest = json.loads(data)
    return (
        isinstance(manifest, dict)
        and manifest.get("name") == "agent-ssh"
        and manifest.get("version") == version
    )


def _record(payload: Path, version: str) -> dict[str, object]:
    if not _manifest_matches(_read_input(payload / "plugin.json"), version):
        raise ValueError("SSH payload does not match the selected runtime version")
    modules = {
        path.parent.name: sha256(_read_input(path)).hexdigest()
        for path in (payload / "transports").glob("*/module.yaml")
    }
    if not modules:
        raise ValueError("SSH runtime payload has no built-in transport modules")
    return {
        "schema": _SCHEMA, "slot": version, "digest": _payload_io()._snapshot_content_sha256(payload),
        "modules": modules,
    }


def _payload_path(slot: Path) -> Path | None:
    binding = slot / _BINDING
    if not os.path.lexists(binding):
        return None
    payload = binding / "payload"
    if binding.resolve(strict=True) != binding or payload.resolve(strict=True) != payload:
        raise ValueError("SSH runtime payload binding is redirected")
    return payload


@lru_cache(maxsize=16)
def _verify_module(version: str, name: str, receipt: bytes, manifest: bytes, content: bytes) -> None:
    # Reuse verification only for byte-identical inputs, not for persistent file paths.
    record = json.loads(receipt)
    modules = record.get("modules") if isinstance(record, dict) else None
    if (
        not isinstance(modules, dict)
        or record.get("schema") != _SCHEMA
        or record.get("slot") != version
        or not _manifest_matches(manifest, version)
        or modules.get(name) != sha256(content).hexdigest()
    ):
        raise ValueError("SSH transport module does not match the installed payload binding")


def resolve_module(prefix: Path, name: str, *, root: Path | None = None) -> Path | None:
    """Resolve the selected interpreter's built-in module without scanning the payload tree."""
    candidate = prefix.parent if prefix.name == ".venv" else prefix
    slot = _slot(root if root is not None else candidate.parent.parent, prefix)
    if slot is None:
        return None
    try:
        payload = _payload_path(slot)
        if payload is None:
            return None
        module = payload / "transports" / name / "module.yaml"
        if module.resolve(strict=True) != module:
            raise ValueError("SSH transport module is redirected")
        _verify_module(
            slot.name, name, _read_input(payload.parent / "binding.json"),
            _read_input(payload / "plugin.json"), _read_input(module),
        )
    except (OSError, ValueError) as error:
        raise RuntimeError(f"cannot resolve the active agent-ssh payload: {error}") from error
    return module


def resolve(root: Path, prefix: Path) -> Path | None:
    slot = _slot(root, prefix)
    if slot is None:
        return None
    try:
        payload = _payload_path(slot)
        if payload is None:
            return None
        if json.loads(_read_input(payload.parent / "binding.json")) != _record(payload, slot.name):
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
        manifest = _read_input(source / "plugin.json")
        (payload / "plugin.json").write_bytes(manifest)
        origin = source / "transports"
        expected = inputs._snapshot_content_sha256(origin)
        shutil.copytree(origin, payload / "transports", symlinks=True)
        if inputs._snapshot_content_sha256(payload / "transports") != expected:
            raise ValueError("SSH transports changed while being copied")
        record = _record(payload, slot.name)
        previous = resolve(root, prefix)
        if previous is not None:
            if json.loads(_read_input(binding / "binding.json")) != record:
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
