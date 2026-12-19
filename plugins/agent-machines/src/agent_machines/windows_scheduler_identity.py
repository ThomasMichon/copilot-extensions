"""Windows Scheduled Task principal and local-clock boundary matching."""

from __future__ import annotations

import re
from datetime import datetime

_WINDOWS_SID_RE = re.compile(r"^S-[0-9]+-[0-9]+(?:-[0-9]+)*$", re.IGNORECASE)
_START_BOUNDARY_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.0{1,7})?"
    r"(?:[+-](?:0[0-9]|1[0-4]):[0-5][0-9])?"
)


def _to_local_datetime(value: datetime) -> datetime:
    """Convert an aware timestamp to the host's local clock."""
    return value.astimezone()


def _valid_windows_sid(value: object) -> str | None:
    if (
        isinstance(value, str)
        and value
        and value == value.strip()
        and _WINDOWS_SID_RE.fullmatch(value) is not None
    ):
        return value
    return None


def _windows_start_matches(boundary: str | None, kind: str, *, hourly: bool) -> bool:
    """Match the renderer's local clock phase, not its registration date."""
    if not isinstance(boundary, str) or _START_BOUNDARY_RE.fullmatch(boundary) is None:
        return False
    try:
        start = datetime.fromisoformat(boundary)
    except ValueError:
        return False
    offset = start.utcoffset()
    if offset is not None:
        if abs(offset.total_seconds()) > 14 * 3600:
            return False
        start = _to_local_datetime(start)
    hour, minute = (0, 5) if hourly else (3 if kind == "self" else 4, 0)
    return (start.hour, start.minute, start.second) == (hour, minute, 0)


def _windows_principal_matches(
    user_id: str | None,
    expected_user: str | None,
    *,
    observed_user: str | None = None,
    observed_computer: str | None = None,
    observed_user_sid: str | None = None,
    principal_sid: str | None = None,
) -> bool:
    """Match Windows task principal identity using verified SID or local-computer authority."""
    if not isinstance(user_id, str) or not isinstance(expected_user, str):
        return False
    if (
        not user_id
        or not expected_user
        or user_id != user_id.strip()
        or expected_user != expected_user.strip()
    ):
        return False
    valid_observed_sid = _valid_windows_sid(observed_user_sid)
    valid_principal_sid = _valid_windows_sid(principal_sid)
    if principal_sid is not None:
        # Never accept contradictory or malformed task-principal SID evidence.
        if (
            valid_principal_sid is None
            or valid_observed_sid is None
            or valid_principal_sid.casefold() != valid_observed_sid.casefold()
        ):
            return False
    # An explicitly expected SID must match the task principal directly (and any
    # observed task SID); never alias it to a different caller SID.
    if _valid_windows_sid(expected_user) is not None:
        if valid_principal_sid is not None and valid_principal_sid.casefold() != expected_user.casefold():
            return False
        return user_id.casefold() == expected_user.casefold()
    if user_id.casefold() == expected_user.casefold():
        return True
    sid_bound_to_expected = (
        valid_observed_sid is not None
        and isinstance(observed_user, str)
        and bool(observed_user)
        and observed_user == observed_user.strip()
        and observed_user.casefold() == expected_user.casefold()
    )
    if (
        sid_bound_to_expected
        and valid_observed_sid is not None
        and _valid_windows_sid(user_id) is not None
        and user_id.casefold() == valid_observed_sid.casefold()
    ):
        return True
    if (
        "\\" in expected_user
        and "\\" not in user_id
        and "@" not in user_id
        and _WINDOWS_SID_RE.fullmatch(user_id) is None
    ):
        authority, sep, account = expected_user.partition("\\")
        if (
            sep
            and authority
            and account
            and "\\" not in account
            and user_id.casefold() == account.casefold()
        ):
            if (
                sid_bound_to_expected
                and valid_principal_sid is not None
                and valid_observed_sid is not None
                and valid_principal_sid.casefold() == valid_observed_sid.casefold()
            ):
                return True
            if (
                principal_sid is None
                and isinstance(observed_computer, str)
                and observed_computer
                and observed_computer == observed_computer.strip()
                and authority.casefold() == observed_computer.casefold()
            ):
                return True
    return False
