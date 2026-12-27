"""Committed metadata retains its UTF-8 bytes even on legacy-code-page hosts."""
from __future__ import annotations

import asyncio
import importlib
from importlib.machinery import ModuleSpec
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

import agent_bridge_contract_git as evidence
import agent_bridge_contract_registry as codec
import prepare_bridge_contract_evidence as preparation


def test_capture_refuses_import_not_owned_by_attributed_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    capture = importlib.import_module("capture_bridge_current_authority")
    name = "agent_remote_driver.session_host.protocol"
    monkeypatch.setattr(
        importlib.util, "find_spec",
        lambda module: ModuleSpec(module, loader=None, origin=str(tmp_path / "different.py")),
    )
    monkeypatch.setattr(
        importlib, "import_module", lambda _: pytest.fail("unattributed module reached import"),
    )
    with pytest.raises(ValueError, match="does not resolve to attributed source"):
        capture.import_committed_module("unused", name, capture.SOURCES[3])


@pytest.mark.parametrize("reference", ["wire", "settings"])
def test_current_authority_capture_refuses_changed_reference_behavior(
    monkeypatch: pytest.MonkeyPatch, reference: str,
) -> None:
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "libs/copilot-driver-core/src"))
    capture = importlib.import_module("capture_bridge_current_authority")
    current = root / capture.CURRENT
    if reference == "wire":
        protocol = importlib.import_module("agent_remote_driver.session_host.protocol")
        vector = json.loads((current / "messages.json").read_text(encoding="utf-8"))
        asyncio.run(capture.verify_wire_vector(protocol, vector))
        with monkeypatch.context() as producer:
            producer.setattr(protocol, "pack_attach", lambda seq, _: protocol.pack_u64(seq))
            with pytest.raises(ValueError, match="wire payload producer differs for attach"):
                asyncio.run(capture.verify_wire_vector(protocol, vector))
        vector["messages"]["attach"]["frame_base64"] = vector["messages"]["ack"]["frame_base64"]
        with pytest.raises(ValueError, match="wire producer differs for attach"):
            asyncio.run(capture.verify_wire_vector(protocol, vector))
    else:
        preferences = importlib.import_module("agent_remote_driver.session_preferences")
        vector = json.loads((current / "wrapper-settings-reader.json").read_text(encoding="utf-8"))
        capture.verify_settings_vector(preferences, vector)
        vector["cases"][0]["values"]["model"] = "not-observed"
        with pytest.raises(ValueError, match="current settings reader differs"):
            capture.verify_settings_vector(preferences, vector)


@pytest.mark.parametrize("reader", ["authority", "preparation"])
def test_committed_provenance_is_not_locale_decoded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reader: str,
) -> None:
    run = subprocess.run

    def git(*arguments: str) -> subprocess.CompletedProcess[bytes]:
        return run(
            ["git", "-c", "core.longpaths=true", "-C", str(tmp_path), *arguments],
            capture_output=True, check=True,
            timeout=10, env=evidence.clean_git_environment(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0,
        )

    chunk = codec.encode({
        "schema": codec.CHUNK_SCHEMA, "schema_version": 1, "contract": "example",
        "record_offset": 0, "provenance": [{"note": "caf\u00e9 \u65e5\u672c\u8a9e"}],
    })
    sha256 = codec.digest(chunk)
    relative = f"{codec.PROVENANCE}example/{sha256}.json"
    index = {
        "schema_version": 2, "deferred_contracts": [],
        "contracts": [{
            "id": "example", "provenance": [], "provenance_chunks": [{
                "contract": "example", "path": relative, "sha256": sha256, "record_count": 1,
            }],
        }],
    }
    for path, data in {codec.REGISTRY: codec.encode(index), relative: chunk}.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    for args in [
        ["init", "-q"], ["add", "."],
        ["-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "commit", "-qm", "Seed Unicode metadata"],
    ]:
        git(*args)
    commit = git("rev-parse", "HEAD").stdout.decode("ascii").strip()

    def legacy_locale(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if kwargs.get("text"):
            kwargs.setdefault("encoding", "cp1252")
        return run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", legacy_locale)
    if reader == "authority":
        capture = importlib.import_module("capture_bridge_current_authority")
        monkeypatch.setattr(evidence, "REPO", tmp_path)
        loaded = codec.load(
            tmp_path, read=lambda path: capture.committed(commit, path).encode("utf-8"),
        )
        assert loaded.inputs[relative] == chunk
        assert loaded.materialized["contracts"][0]["provenance"] == [
            {"note": "caf\u00e9 \u65e5\u672c\u8a9e"},
        ]
    else:
        for relative in preparation.PACKETS:
            packet = tmp_path / relative
            packet.parent.mkdir(parents=True, exist_ok=True)
            packet.write_bytes(codec.encode({"captured_from": {"commit": commit}}))
        assert preparation.prepare(tmp_path, "https://example.invalid/repository.git") == commit
