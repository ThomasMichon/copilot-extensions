#!/usr/bin/env python3
"""Generate and verify the grep-able runbook index for plugins/*/runbooks/*/RUNBOOK.md.

Secondary setup, installation, provisioning, maintenance, recovery, and
specialist procedures live as runbooks under ``plugins/<plugin>/runbooks/<name>/RUNBOOK.md``
so they do not crowd Copilot CLI's upfront ``<available_skills>`` context
window while staying discoverable on demand via a single grep-able index
shipped inside ``copilot-extensions-harness``.

Usage:
  python tools/check_runbook_index.py          # verify index matches repo
  python tools/check_runbook_index.py --write  # regenerate index in place
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
INDEX_PATH = REPO / "plugins" / "copilot-extensions-harness" / "references" / "runbook-index.md"
_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)


def _extract_frontmatter_field(fm: str, key: str) -> str:
    lines = fm.splitlines()
    for idx, line in enumerate(lines):
        if not line.startswith(f"{key}:"):
            continue
        rest = line.split(":", 1)[1].strip()
        if rest in (">", ">-", "|", "|-"):
            collected: list[str] = []
            for nxt in lines[idx + 1 :]:
                if nxt.startswith((" ", "\t")):
                    collected.append(nxt.strip())
                elif not nxt.strip():
                    continue
                else:
                    break
            return " ".join(collected).strip()
        if len(rest) >= 2 and rest[0] == rest[-1] and rest[0] in ("'", '"'):
            return rest[1:-1].replace("''", "'").strip()
        return rest
    return ""


def collect_runbooks(repo: Path = REPO) -> list[tuple[str, str, str, str]]:
    """Return sorted ``(plugin, runbook_name, rel_path, summary)`` entries."""
    rows: list[tuple[str, str, str, str]] = []
    for path in sorted((repo / "plugins").glob("*/runbooks/*/RUNBOOK.md")):
        plugin = path.parents[2].name
        name = path.parent.name
        rel = path.relative_to(repo).as_posix()
        text = path.read_text(encoding="utf-8")
        match = _FRONTMATTER_RE.match(text)
        desc = _extract_frontmatter_field(match.group(1), "description") if match else ""
        desc = " ".join(desc.split()).replace("|", "\\|")
        rows.append((plugin, name, rel, desc))
    return rows


def render_index(rows: list[tuple[str, str, str, str]]) -> str:
    lines = [
        "# Runbook Index",
        "",
        "Grep or scan this index whenever a task needs setup, installation,",
        "provisioning, maintenance, recovery, or specialist guidance not listed",
        "in `<available_skills>`. Open the matching `RUNBOOK.md` under",
        "`~/.copilot/installed-plugins/copilot-extensions/<plugin>/runbooks/<name>/RUNBOOK.md`",
        "(or `<copilot-extensions-repo>/plugins/<plugin>/runbooks/<name>/RUNBOOK.md`).",
        "",
        f"Total indexed runbooks: **{len(rows)}**",
        "",
        "| Plugin | Runbook | Path | Summary |",
        "|---|---|---|---|",
    ]
    for plugin, name, rel, desc in rows:
        lines.append(f"| `{plugin}` | `{name}` | `{rel}` | {desc} |")
    lines.append("")
    return "\n".join(lines)


def check_repo(repo: Path = REPO) -> list[str]:
    rows = collect_runbooks(repo)
    expected = render_index(rows)
    target = repo / "plugins" / "copilot-extensions-harness" / "references" / "runbook-index.md"
    if not target.is_file():
        return [f"{target.relative_to(repo).as_posix()}: missing runbook index; run tools/check_runbook_index.py --write"]
    actual = target.read_text(encoding="utf-8").replace("\r\n", "\n")
    if actual != expected:
        return [f"{target.relative_to(repo).as_posix()}: stale runbook index; run tools/check_runbook_index.py --write"]
    errors: list[str] = []
    for plugin, name, rel, desc in rows:
        if not desc:
            errors.append(f"{rel}: missing frontmatter description for runbook '{name}' in plugin '{plugin}'")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="Regenerate runbook-index.md in place.")
    args = parser.parse_args(argv)
    if args.write:
        rows = collect_runbooks(REPO)
        INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
        INDEX_PATH.write_text(render_index(rows), encoding="utf-8", newline="\n")
        print(f"Wrote {INDEX_PATH.relative_to(REPO).as_posix()} ({len(rows)} runbooks).")
        return 0
    errors = check_repo(REPO)
    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        return 1
    print(f"runbook-index: OK ({len(collect_runbooks(REPO))} runbooks).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
