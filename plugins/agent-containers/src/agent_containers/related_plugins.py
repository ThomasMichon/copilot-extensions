"""Host-to-container related-plugin staging selection for namespace specs."""

from __future__ import annotations

from typing import Any

from plugin_resolve.reflection import selection_spec

from .config import RESTRICTED_PROFILE, TRUSTED_PROFILE


def _trusted_driver_exec_venue(spec: dict[str, Any]) -> dict[str, Any] | None:
    """Return ``spec['venue']`` when it represents a trusted driver-exec member."""
    venue = spec.get("venue")
    if not isinstance(venue, dict):
        return None
    if (
        venue.get("transport") != "driver-exec"
        or venue.get("effective_security_profile") != TRUSTED_PROFILE
        or venue.get("security_profile") != TRUSTED_PROFILE
        or spec.get("security_profile") != TRUSTED_PROFILE
        or venue.get("dispatch_only")
    ):
        return None
    for key in ("configured_security_profile", "observed_security_profile"):
        if key in venue and venue.get(key) != TRUSTED_PROFILE:
            return None
    return venue


def add_related_plugins(
    spec: dict[str, Any], sources: list[str | dict[str, Any]],
) -> dict[str, Any]:
    if sources:
        plugins = [selection_spec(value) for value in sources]
        container = spec.get("container")
        if isinstance(container, dict) and container:
            venue = spec.get("venue")
            if (
                spec.get("security_profile") == RESTRICTED_PROFILE
                or container.get("security_profile") == RESTRICTED_PROFILE
                or (isinstance(venue, dict) and (
                    venue.get("effective_security_profile") == RESTRICTED_PROFILE
                    or venue.get("security_profile") == RESTRICTED_PROFILE
                ))
            ):
                raise RuntimeError("Restricted containers cannot receive host plugin projection")
            container["related_plugins"] = plugins
        elif (venue := _trusted_driver_exec_venue(spec)) is not None:
            venue["related_plugins"] = plugins
        else:
            raise RuntimeError("Restricted containers cannot receive host plugin projection")
    return spec
