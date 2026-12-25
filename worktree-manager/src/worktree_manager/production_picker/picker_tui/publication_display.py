"""Reconcile publication display from Picker row associations and cached claims."""

from __future__ import annotations

from collections.abc import Mapping


def publication_state(row: Mapping[str, object]) -> str | None:
    prs = row.get("prs")
    if not isinstance(prs, list):
        pr = row.get("pr")
        if not isinstance(pr, dict) or pr.get("state") == "creating":
            return None
        prs = [pr]
    if any(
        isinstance(pr, dict) and pr.get("state") in ("open", "active") and pr.get("number")
        for pr in prs
    ):
        return "PR"
    if any(not isinstance(pr, dict) or pr.get("state") not in (
        "merged", "closed", "abandoned", "creating",
    ) for pr in prs):
        return None
    if all(pr["state"] != "creating" for pr in prs) and any(pr["state"] == "merged" for pr in prs):
        return "MERGED"
    return "unpublished"


def cached_landed_label(row: Mapping[str, object]) -> str:
    closure = row.get("closure")
    downstream = closure.get("downstream_obligations") if isinstance(closure, dict) else None
    if isinstance(downstream, dict):
        for field, label in (("dirty", "DIRTY*"), ("unmerged", "WIP*"), ("unknown", "MERGED*")):
            if downstream.get(field) is True:
                return label
    return "MERGED"
