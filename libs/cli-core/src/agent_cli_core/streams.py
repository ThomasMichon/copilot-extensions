"""Composable NDJSON/JSON/table output formatting, stdin batching, and Re-Learn cards."""

from __future__ import annotations

import difflib
import json
import re
import sys
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import Literal, TextIO

OutputFormat = Literal["json", "jsonl", "table"]


class StreamParseError(ValueError):
    """Raised when an NDJSON input line on ``--stdin`` is invalid."""

    def __init__(self, line_number: int, detail: str) -> None:
        super().__init__(f"NDJSON parse error at line {line_number}: {detail}")
        self.line_number = line_number
        self.detail = detail


def emit_records(
    records: Iterable[Mapping[str, object]],
    *,
    fmt: OutputFormat = "json",
    columns: Sequence[str] | None = None,
    stream: TextIO | None = None,
) -> int:
    """Emit structured records in ``json``, ``jsonl`` (NDJSON), or ``table`` format."""
    out = sys.stdout if stream is None else stream
    if fmt == "jsonl":
        count = 0
        for rec in records:
            out.write(json.dumps(dict(rec), separators=(",", ":"), ensure_ascii=False) + "\n")
            out.flush()
            count += 1
        return count

    materialized = [dict(rec) for rec in records]
    if fmt == "json":
        out.write(json.dumps(materialized, indent=2, ensure_ascii=False) + "\n")
        out.flush()
        return len(materialized)

    if fmt != "table":
        raise ValueError(f"Unsupported output format: {fmt!r}")

    if not materialized:
        return 0

    cols = list(columns) if columns else list(materialized[0].keys())
    widths = {col: len(col) for col in cols}
    rows: list[dict[str, str]] = []
    for item in materialized:
        rendered: dict[str, str] = {}
        for col in cols:
            val = item.get(col, "")
            cell = (
                json.dumps(val, ensure_ascii=False)
                if isinstance(val, (dict, list))
                else ("" if val is None else str(val))
            )
            rendered[col] = cell
            if len(cell) > widths[col]:
                widths[col] = len(cell)
        rows.append(rendered)

    header = "  ".join(col.upper().ljust(widths[col]) for col in cols).rstrip()
    out.write(header + "\n")
    for row in rows:
        line = "  ".join(row[col].ljust(widths[col]) for col in cols).rstrip()
        out.write(line + "\n")
    out.flush()
    return len(materialized)


def iter_ndjson_stdin(
    stream: TextIO | None = None,
    *,
    key_field: str | None = None,
) -> Iterator[dict[str, object]]:
    """Yield dict records from NDJSON ``stream`` (or bare IDs wrapped in ``key_field``)."""
    src = sys.stdin if stream is None else stream
    for idx, raw_line in enumerate(src, start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        if not stripped.startswith("{") and key_field is not None:
            if stripped.startswith('"') and stripped.endswith('"'):
                try:
                    parsed_str = json.loads(stripped)
                except ValueError as exc:
                    raise StreamParseError(idx, str(exc)) from None
                if isinstance(parsed_str, str):
                    yield {key_field: parsed_str}
                    continue
            yield {key_field: stripped}
            continue
        try:
            parsed = json.loads(stripped)
        except ValueError as exc:
            raise StreamParseError(idx, str(exc)) from None
        if not isinstance(parsed, dict):
            raise StreamParseError(idx, "expected a JSON object")
        yield parsed


def format_relearn_card(
    prog: str,
    unknown: str,
    *,
    known_verbs: Sequence[str],
    migration_map: Mapping[str, Sequence[str]] | None = None,
    data_examples: Sequence[str] = (),
    proc_examples: Sequence[str] = (),
    json_mode: bool = False,
) -> tuple[str, int]:
    """Render a compact ``[CLI-RELEARN]`` hint card (or JSON error envelope)."""
    norm_mig = (
        {k.lower(): " ".join(v) for k, v in migration_map.items() if v} if migration_map else {}
    )
    direct_replacement = norm_mig.get(unknown.lower())
    candidates = sorted(
        {v for v in (*known_verbs, *norm_mig.keys()) if re.match(r"^[a-z0-9][a-z0-9-]*$", v)}
    )
    raw_matches = difflib.get_close_matches(unknown.lower(), candidates, n=4, cutoff=0.5)
    suggestions: list[str] = []
    if direct_replacement:
        suggestions.append(direct_replacement)
    for match in raw_matches:
        mapped = norm_mig.get(match, match)
        if mapped not in suggestions:
            suggestions.append(mapped)

    if json_mode:
        payload: dict[str, object] = {
            "ok": False,
            "error": "unknown-subcommand",
            "prog": prog,
            "unknown": unknown,
            "suggestions": suggestions,
            "palette": {"DATA": list(data_examples), "PROC": list(proc_examples)},
        }
        if direct_replacement:
            payload["replacement"] = direct_replacement
        return json.dumps(payload, ensure_ascii=False), 2

    if direct_replacement:
        hint = f" Moved to '{prog} {direct_replacement}'."
    elif suggestions:
        hint = f" Did you mean: {', '.join(suggestions)}?"
    else:
        hint = ""
    lines = [f"[CLI-RELEARN] Unknown subcommand '{unknown}' for '{prog}'.{hint}"]
    if data_examples:
        lines.append(f"  [DATA] {', '.join(data_examples)}")
    if proc_examples:
        lines.append(f"  [PROC] {', '.join(proc_examples)}")
    return "\n".join(lines), 2
