"""Bounded-memory project command discovery in a shared user bin."""

from __future__ import annotations

import json
import os
import platform
import sys
import threading
import tracemalloc
from pathlib import Path

import pytest

from agent_worktrees import installer as inst
from agent_worktrees import project_command_discovery as discovery
from agent_worktrees import project_command_templates as templates

_LARGE = 64 * 1024 * 1024


def _sparse(path: Path, head: bytes) -> Path:
    with path.open("wb") as stream:
        stream.write(head)
        stream.truncate(_LARGE)
    return path


@pytest.fixture
def lb(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setattr(inst, "local_bin", lambda: bin_dir)
    return bin_dir


def test_discovery_memory_is_bounded_with_large_foreign_files(lb: Path) -> None:
    inst._deploy_project_binstub("demo")
    _sparse(lb / "copilot", b"\x7fELF\x02\x01\x01")
    _sparse(lb / "copilot.bak", b"#!/bin/sh\n# agent-worktrees project binstub\n")
    _sparse(lb / "tool.exe", b"MZ\x90\x00")

    tracemalloc.start()
    try:
        found = discovery.discover()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert set(found) == {"demo"}
    assert peak < 4 * 1024 * 1024
    assert (lb / "copilot").stat().st_size == _LARGE


def test_streaming_hash_is_bounded(tmp_path: Path) -> None:
    big = _sparse(tmp_path / "big", b"\x7fELF")
    tracemalloc.start()
    try:
        digest = inst._file_sha256(big)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(digest) == 64
    assert peak < 4 * 1024 * 1024


def test_foreign_files_are_not_nominated_and_survive_reconcile(
    monkeypatch: pytest.MonkeyPatch, lb: Path
) -> None:
    snapshot: dict[str, dict[str, object]] = {"projects": {}}
    path = inst.projects_yaml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"projects": {}}', encoding="utf-8")
    monkeypatch.setattr(inst, "read_projects_registry", lambda **_kw: snapshot)
    suffix = ".cmd" if platform.system() == "Windows" else ""
    small = lb / f"othertool{suffix}"
    small.write_text("echo not ours\n", encoding="utf-8")
    elf = lb / f"native{suffix}"
    elf.write_bytes(b"\x7fELF agent-worktrees project binstub\n")
    big = _sparse(lb / f"huge{suffix}", b"# agent-worktrees project binstub\n")

    assert discovery.discover() == {}
    inst.reconcile_binstubs()

    assert small.read_text(encoding="utf-8") == "echo not ours\n"
    assert elf.read_bytes().startswith(b"\x7fELF")
    assert big.stat().st_size == _LARGE


@pytest.mark.skipif(not hasattr(os, "symlink") or platform.system() == "Windows",
                    reason="POSIX symlink semantics")
def test_symlinks_and_non_regular_files_are_skipped(lb: Path, tmp_path: Path) -> None:
    inst._deploy_project_binstub("demo")
    (lb / "linked").symlink_to(lb / "demo")
    (lb / "subdir").mkdir()
    if sys.platform != "win32":
        os.mkfifo(lb / "pipe")

    assert discovery.discover() == {"demo": [lb / "demo"]}


@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize("family", ["current", "traced", "ambient"])
def test_receiptless_rendered_stubs_are_recognized(
    monkeypatch: pytest.MonkeyPatch, lb: Path, windows: bool, family: str
) -> None:
    rendered = templates.render("demo", inst._payload_root(), windows=windows, family=family)
    for name, content in rendered.items():
        (lb / name).write_bytes(content.encode("utf-8"))
    monkeypatch.setattr(platform, "system", lambda: "Windows" if windows else "Linux")

    found = discovery.discover()

    assert sorted(p.name for p in found["demo"]) == sorted(rendered)
    assert inst._read_receipt("demo") is None


def test_receipt_hash_identifies_deployed_stub(monkeypatch: pytest.MonkeyPatch, lb: Path) -> None:
    inst._deploy_project_binstub("demo")
    path = inst._project_binstub_specs("demo")[0][0]
    data = path.read_bytes()
    monkeypatch.setattr(inst, "_is_project_binstub", lambda _text: False)
    monkeypatch.setattr(discovery, "_matches_rendered", lambda *_a: False)

    assert discovery._matches_receipt("demo", path, data)
    assert "demo" in discovery.discover()
    assert not discovery._matches_receipt("demo", path, data + b"# edited\n")


@pytest.mark.skipif(platform.system() == "Windows", reason="POSIX stub name")
def test_legacy_signature_stub_from_older_payload_is_nominated(lb: Path) -> None:
    (lb / "legacy").write_text(
        "#!/usr/bin/env bash\nexec /old/payload/bin/payload/agent-worktrees "
        '--project legacy "$@"\n',
        encoding="utf-8",
    )
    assert discovery.discover() == {"legacy": [lb / "legacy"]}


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux allows non-UTF-8 names")
def test_non_utf8_foreign_names_are_skipped(lb: Path) -> None:
    inst._deploy_project_binstub("demo")
    foreign = lb / os.fsdecode(b"foreign-\xff")
    foreign.write_text("echo not ours\n", encoding="utf-8")

    assert discovery.discover() == {"demo": [lb / "demo"]}
    assert foreign.exists()


def test_oversized_receipt_is_not_loaded_by_discovery(lb: Path) -> None:
    inst._deploy_project_binstub("demo")
    receipt_path = inst._receipt_path("demo")
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt["padding"] = "x" * (8 * 1024 * 1024)
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    path = inst._project_binstub_specs("demo")[0][0]

    tracemalloc.start()
    try:
        matched = discovery._matches_receipt("demo", path, path.read_bytes())
        found = discovery.discover()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert not matched
    assert "demo" in found
    assert peak < 4 * 1024 * 1024
    assert inst._read_receipt("demo") is not None


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFO")
def test_fifo_receipt_does_not_block_discovery(lb: Path) -> None:
    inst._deploy_project_binstub("demo")
    receipt_path = inst._receipt_path("demo")
    receipt_path.unlink()
    if sys.platform != "win32":
        os.mkfifo(receipt_path)
    result: dict[str, dict[str, list[Path]]] = {}
    worker = threading.Thread(
        target=lambda: result.update(found=discovery.discover()), daemon=True
    )

    worker.start()
    worker.join(timeout=10)

    assert not worker.is_alive()
    assert "demo" in result["found"]
