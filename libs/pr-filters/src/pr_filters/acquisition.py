"""Pure executing-driver constraints shared by admission and native acquisition."""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any

from . import Expression, FilterError, _walk

PROTOCOL = "agent-pull-requests.filter-acquisition/v1"
PROTOCOL_V2 = "agent-pull-requests.filter-acquisition/v2"
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_PARAM_NAME = re.compile(r"[A-Za-z][A-Za-z0-9]{0,63}")


def _leaf_field_cover(
    selected: Mapping[str, Any],
    *,
    user_param: str | None,
    group_param: str | None,
) -> set[tuple[str, str]]:
    """Cover both user and group alternatives within one identity field or yield empty."""
    if not selected:
        return set()
    cover: set[tuple[str, str]] = set()
    if "users" in selected:
        if user_param is None:
            return set()
        cover.update((user_param, value) for value in selected["users"])
    if "groups" in selected:
        if group_param is None:
            return set()
        cover.update((group_param, value) for value in selected["groups"])
    return cover


def _queries_v1(node: Mapping[str, Any], fields: Mapping[str, str]) -> set[tuple[str, str]]:
    if "any" in node:
        result: set[tuple[str, str]] = set()
        for child in node["any"]:
            branch = _queries_v1(child, fields)
            if not branch:
                return set()
            result.update(branch)
        return result
    if "all" in node:
        choices = [_queries_v1(child, fields) for child in node["all"]]
    else:
        choices = [{(key, value) for value in node.get(field, {}).get("users", [])}
                   for field, key in fields.items()]
    return min((choice for choice in choices if choice), key=lambda x: (len(x), sorted(x)),
               default=set())


def _queries(
    node: Mapping[str, Any],
    fields: Mapping[str, str],
    group_fields: Mapping[str, str],
) -> set[tuple[str, str]]:
    if "any" in node:
        result: set[tuple[str, str]] = set()
        for child in node["any"]:
            branch = _queries(child, fields, group_fields)
            if not branch:
                return set()
            result.update(branch)
        return result
    if "all" in node:
        choices = [_queries(child, fields, group_fields) for child in node["all"]]
    else:
        candidate_fields = set(fields) | set(group_fields)
        choices = [
            _leaf_field_cover(
                node.get(field, {}),
                user_param=fields.get(field),
                group_param=group_fields.get(field),
            )
            for field in sorted(candidate_fields)
        ]
    return min((choice for choice in choices if choice), key=lambda x: (len(x), sorted(x)),
               default=set())


def _validate_param_map(raw: object, allowed: set[str]) -> Mapping[str, str]:
    if not isinstance(raw, Mapping) or not raw or set(raw) - allowed or any(
        not isinstance(value, str) or _PARAM_NAME.fullmatch(value) is None
        for value in raw.values()
    ):
        raise FilterError("executing acquisition constraints invalid")
    return raw


def plan(expression: Expression, constraints: Mapping[str, Any]) -> list[tuple[str, str] | None]:
    """Validate all identities and the bounded query cover without provider IO."""
    if not isinstance(constraints, Mapping):
        raise FilterError("executing acquisition constraints unsupported")
    protocol = constraints.get("protocol")
    if protocol == PROTOCOL:
        if (
            set(constraints) != {"protocol", "user_ids", "query_fields", "max_query_branches"}
            or constraints["user_ids"] != "uuid-lowercase"
        ):
            raise FilterError("executing acquisition constraints unsupported")
        fields = _validate_param_map(constraints["query_fields"], {"from", "assigned"})
        group_fields: Mapping[str, str] = {}
        validate_groups = False
    elif protocol == PROTOCOL_V2:
        if (
            set(constraints) != {
                "protocol", "user_ids", "group_ids", "query_fields",
                "query_group_fields", "max_query_branches",
            }
            or constraints["user_ids"] != "uuid-lowercase"
            or constraints["group_ids"] != "uuid-lowercase"
        ):
            raise FilterError("executing acquisition constraints unsupported")
        fields = _validate_param_map(constraints["query_fields"], {"from", "assigned"})
        group_fields = _validate_param_map(constraints["query_group_fields"], {"assigned"})
        validate_groups = True
    else:
        raise FilterError("executing acquisition constraints unsupported")
    maximum = constraints["max_query_branches"]
    if type(maximum) is not int or not 1 <= maximum <= 64:
        raise FilterError("executing acquisition constraints invalid")
    where = expression.document()["where"]
    for leaf in _walk(where):
        for field in ("from", "assigned"):
            if any(_UUID.fullmatch(value) is None for value in leaf.get(field, {}).get("users", [])):
                raise FilterError("population requires canonical provider user IDs")
        if validate_groups:
            if any(_UUID.fullmatch(value) is None for value in leaf.get("assigned", {}).get("groups", [])):
                raise FilterError("population requires canonical provider group IDs")
            if "groups" in leaf.get("from", {}):
                raise FilterError("population does not support author group pushdown")
    queries = sorted(
        _queries(where, fields, group_fields) if validate_groups else _queries_v1(where, fields)
    )
    if len(queries) > maximum:
        raise FilterError("population query branch limit")
    return list(queries) if queries else [None]
