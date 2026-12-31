"""Effective identities: the one resolved row per qualified id that every consumer reads.

A plugin can be selected through several marketplaces (aliases), so the roster reads several
registration rows ("members") for one identity. Resolution is one step, in one order:

1. Members not applicable to this host (their parsed platforms exclude it) are set aside first,
   whatever their state. They never merge, claim, conflict, hold a provider or feed installation.
2. The applicable members, plus enabled selections of the same plugin whose source could not be
   read at a known repository, merge by ``merged_state``.
3. A deterministic representative -- independent of selection order -- supplies the source,
   project and dependencies installation uses. A ``required`` identity has exactly one applicable
   member, so its representative is that member.

Namespace claims (every applicable member's name and commands) and retirement holder edges
(every applicable member's dependency entries, or "unknown" when a member's did not parse) are
unions over the members. An unreadable selection makes its identity malformed but, like any
unavailable source, holds no provider by itself. The roster, install plan, ``which``, convergence
and retirement consume only these rows.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import cast

# Source outcomes that leave a selection's registrations unknown.
UNRESOLVED_STATES = frozenset({"malformed", "source-unavailable"})


def merged_state(states: Sequence[str]) -> tuple[str, str | None]:
    """The one state of an identity registered through several applicable members, with why.

    A single member keeps its state; members that are all disabled are disabled; any malformed or
    unavailable member makes the identity ``malformed`` (unresolved: blocked, with its dependents
    deferred, until that source is readable); otherwise several members -- including an enabled and
    a disabled alias -- are ambiguous, a ``conflict``. Callers pass applicable members only; any
    ``not-applicable`` state passed is ignored, and none left is ``not-applicable``.
    """
    states = [state for state in states if state != "not-applicable"]
    if not states:
        return "not-applicable", None
    if len(states) == 1:
        return states[0], None
    listed = f"registered by {len(states)} selections ({', '.join(sorted(set(states)))})"
    if all(state == "disabled" for state in states):
        return "disabled", None
    if any(state in UNRESOLVED_STATES for state in states):
        return "malformed", f"{listed}; one is malformed or its source is unavailable"
    return "conflict", listed


def applicable(row: Mapping[str, object], platform: str) -> bool:
    """Whether ``row`` can exist on ``platform``; a row whose platforms did not parse can."""
    platforms = row.get("platforms")
    return row.get("state") != "not-applicable" and not (isinstance(platforms, list) and platform not in platforms)


def _source(row: Mapping[str, object]) -> Mapping[str, object]:
    source = row.get("source")
    return cast("Mapping[str, object]", source) if isinstance(source, dict) else {}


def label(row: Mapping[str, object]) -> str:
    source = _source(row)
    if "plugin" in source:
        return f"{source['plugin']}@{source.get('marketplace', '')}"
    return str(source.get("registration") or row["id"])


def _order(row: Mapping[str, object]) -> tuple[str, str, str]:
    return label(row), str(_source(row).get("registration", "")), str(row["id"])


def group_key(row: Mapping[str, object]) -> str:
    """Members of one identity: every selection of one plugin name from one repository.

    A plugin directory holds one registration, so its aliases name the same identity whatever
    name each parsed (or failed to parse). A repository registration is its own group.
    """
    source = _source(row)
    if "plugin" in source:
        return f"plugin:{source['plugin']}@{source.get('repository', '')}"
    return f"row:{source.get('repository', '')}:{source.get('registration', '')}:{row['id']}"


def _edges(row: Mapping[str, object]) -> list[str] | None:
    """Every dependency entry a member could mean; ``None`` when its dependencies are unknown."""
    for field in ("dependencies", "dependency_hints"):
        value = row.get(field)
        if isinstance(value, list):
            return [str(entry) for entry in cast("list[object]", value)]
    return None


def _strings(value: object) -> list[str]:
    return [str(item) for item in cast("list[object]", value)] if isinstance(value, list) else []


def identities(
    members: Iterable[Mapping[str, object]], plugin_outcomes: Mapping[str, Mapping[str, object]], platform: str,
) -> list[dict[str, object]]:
    """One effective row per (group, id), before collisions and dependencies are resolved."""
    groups: dict[str, list[Mapping[str, object]]] = {}
    for row in members:
        groups.setdefault(group_key(row), []).append(row)
    unreadable: dict[str, list[tuple[str, str]]] = {}
    for key, outcome in sorted(plugin_outcomes.items()):
        if outcome.get("state") in UNRESOLVED_STATES and outcome.get("repository"):
            group = f"plugin:{key.split('@', 1)[0]}@{outcome['repository']}"
            unreadable.setdefault(group, []).append((str(outcome["state"]), key))
    result: list[dict[str, object]] = []
    for group, rows in sorted(groups.items()):
        rows = sorted(rows, key=_order)
        live = [row for row in rows if applicable(row, platform)]
        excluded = sorted(label(row) for row in rows if not applicable(row, platform))
        if not live:
            for identity in dict.fromkeys(str(row["id"]) for row in rows):
                representative = next(row for row in rows if str(row["id"]) == identity)
                result.append({
                    **representative, "state": "not-applicable", "group": group, "selections": [],
                    "excluded": excluded, "dependency_edges": [], "dependencies_known": True,
                })
            continue
        # A selection that produced a row (even a blocked one) votes once, through that row.
        produced = {label(row) for row in rows}
        votes = [(str(row["state"]), label(row)) for row in live] + [
            vote for vote in unreadable.get(group, []) if vote[1] not in produced
        ]
        state, detail = merged_state([vote for vote, _label in votes])
        selections = sorted(selection for _vote, selection in votes)
        edges = [_edges(row) for row in live]
        # An unreadable selection's dependencies are unknown like any unavailable source's: it makes
        # the identity malformed, but (as retirement is owner-scoped) holds no provider by itself.
        known = all(entries is not None for entries in edges)
        shared: dict[str, object] = {
            "state": state, "group": group, "selections": selections, "excluded": excluded,
            "commands": list(dict.fromkeys(command for row in live for command in _strings(row.get("commands")))),
            "claimed_names": sorted({str(row["name"]) for row in live if isinstance(row.get("name"), str)}),
            "dependency_edges": sorted({entry for entries in edges for entry in entries or ()}),
            "dependencies_known": known,
            # What dependents' attribution names: each malformed member (a failed parse is known
            # only by its selection) and each unreadable selection.
            "unresolved_members": sorted(
                {str(row["id"]) for row in live if row["state"] == "malformed"}
                | {key for _state, key in unreadable.get(group, []) if key not in produced}
            ),
        }
        named = [str(row["id"]) for row in live if not row.get("unnamed")]
        for identity in dict.fromkeys(named) or [str(live[0]["id"])]:
            representative = next((row for row in live if str(row["id"]) == identity), live[0])
            row = {**representative, **shared}
            if detail is not None:
                row["error"] = f"{detail}: {', '.join(selections)}"
            result.append(row)
    return result


def unique(rows: Iterable[Mapping[str, object]]) -> list[dict[str, object]]:
    """Exactly one row per id: applicable rows win over excluded ones; several merge by the rule."""
    by_id: dict[str, list[Mapping[str, object]]] = {}
    for row in rows:
        by_id.setdefault(str(row["id"]), []).append(row)
    result: list[dict[str, object]] = []
    for identity in sorted(by_id):
        group = sorted(by_id[identity], key=lambda row: (str(row.get("group", "")), _order(row)))
        live = [row for row in group if row.get("state") != "not-applicable"] or group[:1]
        merged = dict(live[0])
        if len(live) > 1:
            state, detail = merged_state([str(row["state"]) for row in live])
            merged["state"] = state
            if detail is not None:
                merged["error"] = detail
            merged["commands"] = list(dict.fromkeys(c for row in live for c in _strings(row.get("commands"))))
            merged["dependency_edges"] = sorted({
                entry for row in live for entry in (_strings(row.get("dependency_edges")) or (_edges(row) or []))
            })
            merged["dependencies_known"] = all(
                bool(row.get("dependencies_known", _edges(row) is not None)) for row in live
            )
            merged["conflicts"] = sorted({c for row in live for c in _strings(row.get("conflicts"))})
            merged["unresolved_members"] = sorted({m for row in live for m in _strings(row.get("unresolved_members"))})
        result.append(merged)
    return result


def holder_edges(row: Mapping[str, object] | None) -> set[str] | None:
    """The dependency entries an identity's applicable members could mean; ``None`` if unknown.

    An identity with no applicable member holds nothing.
    """
    if row is None or row.get("state") == "not-applicable":
        return set()
    if not row.get("dependencies_known", _edges(row) is not None):
        return None
    edges = _strings(row.get("dependency_edges")) if "dependency_edges" in row else (_edges(row) or [])
    return set(edges)
