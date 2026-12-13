"""Steering -- the card + steer seam that lets a dispatched agent block on
**operator input** and be woken with the answer.

A goal-loop worker sometimes needs a decision only a human can make (screen a
review draft before it posts, choose between resolutions, confirm a risky step).
Rather than sit on a live session, it **posts a card** describing what it needs
and **suspends**; the operator answers later through any surface (the DISPATCH
picker pivot, an ``ask_user`` skill, a raw CLI call), and the coordinator **wakes
the worker** with the answer. This is the human-in-the-loop analogue of
*hibernate-the-wait* (which blocks on a machine condition).

This module is the pure, dependency-free core:

* :func:`parse_request_input` turns the compact ``--request-input`` spec a card
  carries into a structured field list a renderer can lay out.
* :func:`build_card` assembles the stored card object from its parts.
* :func:`validate_steer_fields` checks an operator's submitted answer against the
  card's declared fields (best-effort; unknown fields pass through).

The queue stores the card/steer objects opaquely, so the coordinator stays a
**general** steering substrate -- nothing here is review-specific.
"""

from __future__ import annotations

from typing import Any

import hashlib
import json
import re

# The field schema lives in the owner-neutral steering_fields module (one shape
# for the parser and every reader of a form); re-exported here.
from .steering_fields import (  # noqa: F401
    FIELD_CHOICE,
    FIELD_CHOICE_TYPES,
    FIELD_MULTICHOICE,
    FIELD_NAME_RE,
    FIELD_TEXT,
    FIELD_TEXTAREA,
    FIELD_TYPES,
    field_list_problem,
)

#: Bounds so a card can never balloon into a transcript (mirrors the progress
#: beat's discipline).
CARD_TITLE_MAX = 200
CARD_STATUS_MAX = 400
CARD_BODY_MAX = 20000


class SteeringError(ValueError):
    """A malformed request-input spec or an invalid steer submission."""


def steer_wake_message(task_id: str, message: str | None) -> str:
    return message or (
        f"Task {task_id} received steering. Resume, run `agent-dispatch "
        f"steer take {task_id} --all`, re-read the task for any direction "
        "or ambient-state changes, and continue."
    )


def logical_candidate_digest(
    *,
    payload_inline: object = None,
    payload_ref: object = None,
    prompt: object = "",
) -> str:
    """Canonical digest of a task spec's logical candidate content.

    Omitted ``prompt`` normalizes to ``""`` to match the coordinator create default.
    """
    canonical = json.dumps(
        {
            "payload_inline": payload_inline,
            "payload_ref": payload_ref,
            "prompt": "" if prompt is None else prompt,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def steer_request_fingerprint(
    *, fields: dict[str, Any], sender: str | None, wake_requested: bool,
    wake_message: str | None, expected_status: str | None, expected_revision: str | None,
    candidate_digest: str | None = None,
    expected_candidate_digest: str | None = None,
    expected_candidate_revision: int | None = None,
    emitter_scope: dict[str, object] | None = None,
    candidate_fields: dict[str, object] | None = None,
) -> str:
    """Bind a retry key to the complete canonical request, not only its answer."""
    request: dict[str, object] = {
        "fields": fields, "sender": sender, "wake": wake_requested, "message": wake_message,
        "expected_status": expected_status, "expected_revision": expected_revision,
    }
    if candidate_digest is not None:
        request["candidate_digest"] = candidate_digest
    if expected_candidate_digest is not None:
        request["expected_candidate_digest"] = expected_candidate_digest
    if expected_candidate_revision is not None:
        request["expected_candidate_revision"] = expected_candidate_revision
    if emitter_scope is not None:
        request["emitter_scope"] = emitter_scope
    if candidate_fields is not None:
        request["candidate_fields"] = candidate_fields
    try:
        payload = json.dumps(
            request, sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise SteeringError("steering request must contain finite JSON values") from exc
    return hashlib.sha256(payload).hexdigest()


def _clip(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    return value if len(value) <= limit else value[:limit]


def parse_request_input(spec: str | None) -> list[dict[str, Any]]:
    """Parse a compact ``--request-input`` spec into a structured field list.

    Grammar (comma-separated fields; each ``name:type`` or ``name`` [=> text]):

    * ``feedback`` / ``feedback:text`` -> a one-line text field
    * ``notes:textarea`` -> a multi-line text field
    * ``decision:choice[revise,post-approved,hold-all]`` -> a single-select
    * ``tags:multichoice[perf,api,ux]`` -> a multi-select (answer is a JSON array)
    * ``reason:textarea?feedback=Reject`` -> a field shown only while the
      ``feedback`` choice equals ``Reject``
    * **Every choice/multichoice field always allows a free-text "Other…"
      answer** (``allow_other: true``) -- an operator is never limited to the
      card author's declared options, no matter which recipe/skill authored
      the card. A trailing ``*`` option (e.g.
      ``severity:choice[low,med,high,*]``) is still accepted and stripped from
      ``options`` for backward compatibility with specs written before this
      was the default, but it is now a no-op: omitting it changes nothing.

    Returns ``[{"name", "type", "options"?, "allow_other"?, "show_when"?}]``
    (``options`` + ``allow_other`` only for a choice/multichoice;
    ``show_when={"field", "equals"}`` for a conditional field). A ``None``/empty
    spec yields ``[]`` (a card with no form -- a pure status/notification card).
    Raises :class:`SteeringError` on a malformed spec so a producer catches the
    mistake early.

    Commas inside ``choice[...]`` / ``multichoice[...]`` are **not** field
    separators; the bracket content is parsed first, then the remainder split on
    top-level commas.
    """
    if not spec or not spec.strip():
        return []

    fields: list[dict[str, Any]] = []
    seen: set[str] = set()
    i = 0
    text = spec.strip()
    n = len(text)
    while i < n:
        # Read a field token up to the next top-level comma, honoring a [...] run.
        start = i
        depth = 0
        while i < n:
            ch = text[i]
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                break
            i += 1
        token = text[start:i].strip()
        i += 1  # skip the comma
        if not token:
            continue
        name, _sep, type_part = token.partition(":")
        name = name.strip()
        type_part = type_part.strip()
        if not FIELD_NAME_RE.match(name):
            raise SteeringError(
                f"invalid field name {name!r} (letters, digits, _-, leading letter)"
            )
        if name in seen:
            raise SteeringError(f"duplicate field {name!r}")
        seen.add(name)

        if not type_part:
            fields.append({"name": name, "type": FIELD_TEXT})
            continue

        condition_index = None
        depth = 0
        for index, char in enumerate(type_part):
            if char == "[":
                depth += 1
            elif char == "]":
                depth = max(0, depth - 1)
            elif char == "?" and depth == 0:
                condition_index = index
                break
        if condition_index is None:
            condition_part = ""
        else:
            type_part, condition_part = (
                type_part[:condition_index],
                type_part[condition_index + 1:],
            )
        type_part = type_part.strip()
        show_when = None
        if condition_index is not None:
            source, equals_sep, expected = condition_part.partition("=")
            source = source.strip()
            expected = expected.strip()
            if (
                not equals_sep
                or not FIELD_NAME_RE.match(source)
                or not expected
            ):
                raise SteeringError(
                    f"field {name!r}: condition must be '?choice_field=value'"
                )
            show_when = {"field": source, "equals": expected}

        m = re.match(r"^(choice|multichoice)\[(.*)\]$", type_part)
        if m:
            ftype = m.group(1)
            raw = [o.strip() for o in m.group(2).split(",") if o.strip()]
            # Every choice/multichoice field allows a free-text "Other…"
            # answer by default -- an operator is never stuck with only the
            # card author's declared options. A trailing/anywhere ``*``
            # sentinel is still accepted and stripped for backward
            # compatibility with specs written before this was the default,
            # but it is not a real option and no longer changes behavior.
            options = [o for o in raw if o != "*"]
            if not options:
                raise SteeringError(f"{ftype} field {name!r} has no options")
            field = {"name": name, "type": ftype, "options": options, "allow_other": True}
            if show_when:
                field["show_when"] = show_when
            fields.append(field)
            continue

        if type_part not in FIELD_TYPES or type_part in FIELD_CHOICE_TYPES:
            raise SteeringError(
                f"field {name!r}: unknown type {type_part!r} "
                f"(text | textarea | choice[a,b,...] | multichoice[a,b,...]; "
                f"add * for an Other option)"
            )
        field = {"name": name, "type": type_part}
        if show_when:
            field["show_when"] = show_when
        fields.append(field)

    problem = field_list_problem(fields)
    if problem:
        raise SteeringError(problem)
    return fields


def build_card(
    *,
    title: str | None = None,
    status: str | None = None,
    link: str | None = None,
    body: str | None = None,
    request_input: list[dict[str, Any]] | None = None,
    ts: float | None = None,
) -> dict[str, Any]:
    """Assemble the stored card object from its parts (bounds-checked).

    A card is the glanceable brief the operator sees for a blocked task: a
    ``title`` + one-line ``status`` overview + an optional ``link`` (to the rich
    artifact) + a scrollable ``body`` + the ``request_input`` form to fill. All
    parts are optional; a card with a non-empty ``request_input`` marks the task
    as *awaiting operator steering*.
    """
    card: dict[str, Any] = {}
    t = _clip(title, CARD_TITLE_MAX)
    if t:
        card["title"] = t
    s = _clip(status, CARD_STATUS_MAX)
    if s:
        card["status"] = s
    link = (link or "").strip()
    if link:
        card["link"] = link
    b = _clip(body, CARD_BODY_MAX)
    if b:
        card["body"] = b
    if request_input:
        card["request_input"] = request_input
    if ts is not None:
        card["ts"] = ts
    return card


def _decode_multi(value: object) -> list[str]:
    """Decode a multichoice answer into a list of member strings.

    The form encodes a multi-select answer as a JSON array string (so a member
    that contains a comma -- e.g. an ``Other…`` free-text answer -- survives).
    Falls back to a comma-split for a bare string, and tolerates an already-
    decoded list. Never raises.
    """
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    if value is None:
        return []
    s = str(value).strip()
    if s.startswith("[") and s.endswith("]"):
        try:
            decoded = json.loads(s)
            if isinstance(decoded, list):
                return [str(v) for v in decoded]
        except (ValueError, TypeError):
            pass
    return [p.strip() for p in s.split(",") if p.strip()]


def validate_steer_fields(fields: dict[str, Any], request_input: list[dict[str, Any]] | None) -> None:
    """Best-effort check of an operator's submitted answer against a card's form.

    * A declared **choice**/**multichoice** field always carries
      ``allow_other`` (the default since every such field allows a free-text
      "Other…" answer), so any value passes validation -- this check exists
      for forward/backward compatibility with any field that predates that
      default or has it explicitly suppressed, not as an active gate today.
      A ``multichoice`` value is a JSON array of members, each validated the
      same way.
    * Extra/unknown fields pass through (forward-compatible; a surface may send
      more than the card asked for).
    * A missing field is allowed here (a surface may enforce "required" itself);
      the point is to catch a *wrong choice*, not to gate submission.

    Raises :class:`SteeringError` on a value outside a declared choice set
    (only reachable today for a field with ``allow_other`` explicitly unset).
    """
    if not request_input:
        return
    by_name = {f["name"]: f for f in request_input if isinstance(f, dict) and "name" in f}
    for key, value in fields.items():
        spec = by_name.get(key)
        condition = spec.get("show_when") if spec else None
        if condition and str(fields.get(condition["field"], "")) != condition["equals"]:
            raise SteeringError(
                f"field {key!r} is only valid when "
                f"{condition['field']!r}={condition['equals']!r}"
            )
        if not spec or spec.get("type") not in FIELD_CHOICE_TYPES:
            continue
        if spec.get("allow_other"):
            continue  # a declared Other -> any free-text value is valid
        options = spec.get("options") or []
        if spec.get("type") == FIELD_MULTICHOICE:
            for member in _decode_multi(value):
                if member not in options:
                    raise SteeringError(
                        f"field {key!r} member {member!r} is not one of {options}"
                    )
        elif value is not None and str(value) not in options:
            raise SteeringError(
                f"field {key!r}={value!r} is not one of {options}"
            )
