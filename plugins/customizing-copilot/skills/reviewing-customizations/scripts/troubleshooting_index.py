"""Per-plugin troubleshooting-category coverage registry.

A plugin may ship a ``troubleshooting-index.json`` at its payload root,
alongside (but independent of) ``instruction-projections.json``. It declares
the "what do I do when X happens" failure-mode categories that plugin claims
to own an ambient answer for -- e.g. ``agent-worktrees`` claiming
``claims-ledger`` and ``resource-obligations``.

This module validates that declaration and checks it against the plugin's own
*static* instruction projections (never against a consumer repo's synced
copies, never against skills): every declared category must have at least one
of its ``markers`` strings actually present in the rendered body of one of the
plugin's declared projection templates or always-on (``alwaysApply: true``)
plugin rules (``rules/*.mdc``). A category that is claimed but not
backed by any ambient pointer is exactly the failure mode
``efforts/2026/10/02 ambient-guidance-navigability`` calls a "dead end" --
content that exists only behind a skill trigger an agent has no reason to
phrase-match into.

This module is deliberately independent of ``instruction_projections.py``'s
own (much larger) validation/render/sync machinery -- it only needs to read
already-declared projection templates, never render, sync, or lock them.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

DECLARATION_SCHEMA = "copilot-extensions.troubleshooting-index"
DECLARATION_VERSION = 1
DECLARATION_FILE = "troubleshooting-index.json"

# instruction_projections.py's own declaration file/schema names, duplicated
# here as plain strings (not imported) to keep this module load-independent
# of that one -- both may load a plugin's instruction-projections.json, but
# neither depends on the other's internals.
PROJECTIONS_FILE = "instruction-projections.json"

MAX_CATEGORIES = 32
MAX_MARKERS_PER_CATEGORY = 8


class TroubleshootingIndexError(ValueError):
    """Raised for a malformed troubleshooting-index.json declaration."""


@dataclass(frozen=True)
class Category:
    id: str
    summary: str
    pointer: str
    markers: tuple[str, ...]


def _require_str(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TroubleshootingIndexError(
            f"{field_name} must be a non-empty string"
        )
    return value


def load_declaration(path: Path) -> list[Category]:
    """Load and validate a troubleshooting-index.json declaration.

    Raises :class:`TroubleshootingIndexError` on any malformed input --
    validation fails closed rather than skipping bad entries.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TroubleshootingIndexError(f"{path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise TroubleshootingIndexError(f"{path}: declaration must be an object")
    if raw.get("schema") != DECLARATION_SCHEMA:
        raise TroubleshootingIndexError(
            f"{path}: schema must be {DECLARATION_SCHEMA!r}"
        )
    version = raw.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version != DECLARATION_VERSION:
        raise TroubleshootingIndexError(
            f"{path}: version must be {DECLARATION_VERSION!r}"
        )

    categories_raw = raw.get("categories")
    if not isinstance(categories_raw, list) or not categories_raw:
        raise TroubleshootingIndexError(
            f"{path}: categories must be a non-empty array"
        )
    if len(categories_raw) > MAX_CATEGORIES:
        raise TroubleshootingIndexError(
            f"{path}: categories exceeds max of {MAX_CATEGORIES}"
        )

    seen_ids: set[str] = set()
    categories: list[Category] = []
    for entry in categories_raw:
        if not isinstance(entry, dict):
            raise TroubleshootingIndexError(f"{path}: each category must be an object")
        category_id = _require_str(entry.get("id"), field_name="category id")
        if category_id in seen_ids:
            raise TroubleshootingIndexError(f"{path}: duplicate category id {category_id!r}")
        seen_ids.add(category_id)
        summary = _require_str(entry.get("summary"), field_name=f"{category_id}.summary")
        pointer = _require_str(entry.get("pointer"), field_name=f"{category_id}.pointer")
        markers_raw = entry.get("markers")
        if not isinstance(markers_raw, list) or not markers_raw:
            raise TroubleshootingIndexError(
                f"{path}: {category_id}.markers must be a non-empty array"
            )
        if len(markers_raw) > MAX_MARKERS_PER_CATEGORY:
            raise TroubleshootingIndexError(
                f"{path}: {category_id}.markers exceeds max of "
                f"{MAX_MARKERS_PER_CATEGORY}"
            )
        markers = tuple(
            _require_str(marker, field_name=f"{category_id}.markers[]")
            for marker in markers_raw
        )
        categories.append(
            Category(id=category_id, summary=summary, pointer=pointer, markers=markers)
        )

    return categories


def _projection_template_bodies(plugin_root: Path) -> list[str]:
    """Read the rendered body of every static projection template a plugin
    declares in its own ``instruction-projections.json``.

    Returns an empty list if the plugin declares no static projections at
    all (or the declaration/template is unreadable) -- coverage checking
    treats that the same as "no ambient content backs this category", which
    is the fail-closed behavior the guard test relies on.
    """
    declaration_path = plugin_root / PROJECTIONS_FILE
    if not declaration_path.is_file():
        return []
    try:
        raw = json.loads(declaration_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    if not isinstance(raw, dict):
        return []
    projections = raw.get("projections")
    if not isinstance(projections, list):
        return []

    bodies: list[str] = []
    plugin_root_resolved = plugin_root.resolve()
    for projection in projections:
        if not isinstance(projection, dict):
            continue
        template = projection.get("template")
        if not isinstance(template, str):
            continue
        template_path = plugin_root / template
        try:
            resolved = template_path.resolve()
        except OSError:
            continue
        if resolved != plugin_root_resolved and plugin_root_resolved not in resolved.parents:
            # Refuse a declared template path that escapes the plugin root
            # (e.g. "../../other-plugin/...") -- coverage must never be
            # satisfied by a marker in a file the plugin doesn't itself ship.
            continue
        if not resolved.is_file():
            continue
        try:
            bodies.append(resolved.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
    return bodies


_ALWAYS_APPLY_TRUE = re.compile(r"alwaysApply:[ \t]*true[ \t]*")


def _split_frontmatter(text: str) -> tuple[list[str], str] | None:
    """Return (frontmatter lines, body) for a ``---``-delimited rule."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        return None
    for index in range(1, len(lines)):
        if lines[index].rstrip() == "---":
            frontmatter = [line.rstrip("\r\n") for line in lines[1:index]]
            return frontmatter, "".join(lines[index + 1 :])
    return None


def _rule_dirs(plugin_root: Path) -> list[Path]:
    manifest = plugin_root / "plugin.json"
    declared: object = None
    if manifest.is_file():
        try:
            raw = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raw = None
        if isinstance(raw, dict):
            declared = raw.get("rules")
    if not declared:
        return [plugin_root / "rules"]
    if isinstance(declared, str):
        entries = [declared]
    elif isinstance(declared, dict):
        entries = [value for value in declared.values() if isinstance(value, str)]
    elif isinstance(declared, list):
        entries = [value for value in declared if isinstance(value, str)]
    else:
        entries = []
    return [plugin_root / entry for entry in entries]


def _always_apply_rule_bodies(plugin_root: Path) -> list[str]:
    """Read the body of every always-on plugin rule (``rules/*.mdc`` whose
    frontmatter sets ``alwaysApply: true``) the plugin ships. A
    disabled-by-default rule is not ambient, and frontmatter such as the
    description is not shown as guidance, so neither counts as coverage."""
    bodies: list[str] = []
    plugin_root_resolved = plugin_root.resolve()
    for rule_dir in _rule_dirs(plugin_root):
        try:
            resolved_dir = rule_dir.resolve()
        except OSError:
            continue
        if resolved_dir != plugin_root_resolved and plugin_root_resolved not in resolved_dir.parents:
            continue
        if not resolved_dir.is_dir():
            continue
        for rule in sorted(resolved_dir.glob("*.mdc")):
            try:
                text = rule.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            parsed = _split_frontmatter(text)
            if parsed is None:
                continue
            frontmatter, body = parsed
            if any(_ALWAYS_APPLY_TRUE.fullmatch(line) for line in frontmatter):
                bodies.append(body)
    return bodies


def uncovered_categories(plugin_root: Path) -> list[Category]:
    """Return every category a plugin's troubleshooting-index.json declares
    that has no marker present in any of that plugin's static projection
    templates or always-on plugin rules.

    Returns an empty list if the plugin has no troubleshooting-index.json at
    all -- the registry is opt-in, not mandatory. Fails closed the moment a
    plugin *does* opt in: any category with zero matching markers is
    reported, never silently dropped.
    """
    declaration_path = plugin_root / DECLARATION_FILE
    if not declaration_path.is_file():
        return []
    categories = load_declaration(declaration_path)
    bodies = _projection_template_bodies(plugin_root) + _always_apply_rule_bodies(plugin_root)
    combined = "\n".join(bodies)

    uncovered: list[Category] = []
    for category in categories:
        if not any(marker in combined for marker in category.markers):
            uncovered.append(category)
    return uncovered


def iter_plugin_roots(plugins_dir: Path) -> Iterable[Path]:
    if not plugins_dir.is_dir():
        return []
    return sorted(p for p in plugins_dir.iterdir() if p.is_dir())
