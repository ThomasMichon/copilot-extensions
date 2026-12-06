"""Actor-free read/parse counts for exact-content packed-ref reuse."""

from __future__ import annotations

import importlib
from pathlib import Path
import sys
from types import ModuleType
from typing import cast

import pytest

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ModuleType("unit_packed_ref_reader")
PACKAGE.__path__ = [str(ROOT / "plugins/agent-worktrees/src/agent_worktrees")]
sys.modules[PACKAGE.__name__] = PACKAGE
MEMO = importlib.import_module(PACKAGE.__name__ + ".git_classification_memo")


def test_fresh_reads_reuse_only_identical_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    name = "refs/heads/example"
    original, changed = "a" * 40, "b" * 40
    texts = [f"{oid} {name}\n" for oid in (original, changed)]
    selected = texts[0]
    reads: list[Path] = []
    parses: list[str] = []
    parse = MEMO._parse_packed_refs

    def read(path: Path, *, encoding: str) -> str:
        assert encoding == "utf-8"
        reads.append(path)
        return selected

    def counted_parse(text: str) -> dict[str, str]:
        parses.append(text)
        return cast(dict[str, str], parse(text))

    MEMO.clear()
    monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(MEMO, "_parse_packed_refs", counted_parse)
    common = Path("fixture")
    try:
        first = MEMO._packed_refs(common)
        assert first == {name: original}
        first[name] = changed
        assert MEMO._packed_refs(common) == {name: original}
        selected = texts[1]
        assert MEMO._packed_refs(common) == {name: changed}
        assert MEMO._packed_refs(common) == {name: changed}
        selected = texts[0]
        assert MEMO._packed_refs(common) == {name: original}
        assert reads == [common / "packed-refs"] * 5
        assert parses == texts
    finally:
        MEMO.clear()
