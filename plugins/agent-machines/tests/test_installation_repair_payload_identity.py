from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
from typing import Any, BinaryIO, SupportsIndex, cast

import pytest

from agent_machines import installation_repair_admission as admission_api
from agent_machines.installation_repair_admission import RepairAdmissionError

pytestmark = pytest.mark.guard


def test_payload_identity_admits_large_payload_and_binds_its_tail(tmp_path: Path) -> None:
    root = tmp_path / "payload"
    root.mkdir()
    expected: list[tuple[str, str]] = []
    for index in range(9):
        entry = root / f"part-{index}.bin"
        with entry.open("wb") as stream:
            stream.truncate(8 * 1024 * 1024)
        expected.append((entry.name, hashlib.sha256(b"\0" * (8 * 1024 * 1024)).hexdigest()))

    original = admission_api.payload_identity(root)
    assert original == admission_api.digest(expected)
    with entry.open("r+b") as stream:
        stream.seek(-1, os.SEEK_END)
        stream.write(b"x")
    assert admission_api.payload_identity(root) != original


@pytest.mark.parametrize("change", ["total-bound", "file-growth", "file-shrink"])
def test_payload_identity_preserves_streaming_bounds_and_change_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    root = tmp_path / "payload"
    root.mkdir()
    entry = root / "entry"
    entry.write_bytes(b"content")
    original_open = Path.open
    reads: list[int] = []
    monkeypatch.setattr(admission_api, "_PAYLOAD_HASH_CHUNK_BYTES", 3)
    monkeypatch.setattr(admission_api, "_PAYLOAD_MAX_BYTES", 6 if change == "total-bound" else 32)
    monkeypatch.setattr(admission_api, "_PAYLOAD_MAX_FILE_BYTES", 8)

    class ObservedStream(io.BytesIO):
        def read(self, size: SupportsIndex | None = -1, /) -> bytes:
            assert isinstance(size, int)
            reads.append(size)
            assert 0 < size <= 3
            return super().read(size)

    def opened(path: Path, *args: Any, **kwargs: Any) -> BinaryIO:
        if path == entry:
            content = {
                "total-bound": b"content",
                "file-growth": b"content++",
                "file-shrink": b"short",
            }[change]
            return ObservedStream(content)
        return cast(BinaryIO, original_open(path, *args, **kwargs))

    monkeypatch.setattr(Path, "open", opened)
    with pytest.raises(RepairAdmissionError, match="content bound or changed"):
        admission_api.payload_identity(root)
    assert reads
