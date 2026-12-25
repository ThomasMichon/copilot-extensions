"""Export original analysis units without replacing the native CLI cases."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

_path = Path(__file__).resolve().parents[1] / "test_check_asyncio_timeout_handlers.py"
_spec = importlib.util.spec_from_file_location("promotion_original_asyncio_timeout_guard", _path)
assert _spec is not None and _spec.loader is not None
_original = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _original
_spec.loader.exec_module(_original)

guard = _original.guard
for _name in (
    "test_parent_maps_only_for_matching_files",
    "test_breadth_first_call_and_file_order",
    "test_invalid_source_is_still_ignored",
    "test_no_matching_calls_still_validates_path",
    "test_read_errors_still_propagate",
):
    assert _name not in globals(), f"duplicate original asyncio-timeout test: {_name}"
    globals()[_name] = getattr(_original, _name)


def test_unmatched_ascii_skips_ast_parse_while_non_ascii_still_parses(
    guard: object, tmp_path: Path, monkeypatch: object,
) -> None:
    import ast
    from typing import Any

    module: Any = guard
    patch: Any = monkeypatch
    plain = tmp_path / "plain.py"
    plain.write_text("import asyncio\nasync def f() -> int:\n    return 1\n", encoding="utf-8")
    homoglyph = tmp_path / "homoglyph.py"
    homoglyph.write_text(
        "import asyncio\nasync def f(proc):\n"
        "    try:\n"
        "        await asyncio.\uff57\uff41\uff49\uff54\uff3f\uff46\uff4f\uff52(proc.wait(), timeout=1)\n"
        "    except TimeoutError:\n"
        "        pass\n",
        encoding="utf-8",
    )
    parsed: list[str] = []
    original_parse = ast.parse

    def record_parse(source: str, *args: Any, **kwargs: Any) -> Any:
        parsed.append(source)
        return original_parse(source, *args, **kwargs)

    patch.setattr(module, "REPO", tmp_path)
    patch.setattr(module.ast, "parse", record_parse)
    assert module._analyze(plain) == []
    assert parsed == []
    problems = module._analyze(homoglyph)
    assert len(problems) == 1
    assert "missing asyncio.TimeoutError" in problems[0]
    assert len(parsed) == 1
