"""Canonical credential fields and their shared write constraints."""

from __future__ import annotations

ATTRIBUTES = {
    "password": "Password",
    "username": "UserName",
    "url": "URL",
    "title": "Title",
    "notes": "Notes",
}
_ALIASES = {attribute: name for name, attribute in ATTRIBUTES.items()}


def canonical_field(field: str) -> str:
    return _ALIASES.get(field, field)


def attribute_name(field: str) -> str:
    return ATTRIBUTES.get(field, field)


def password_write_error(password: str | None) -> str | None:
    if isinstance(password, str) and ("\n" in password or "\r" in password):
        return "Passwords must be single-line; encode multi-line values or use an attachment."
    return None
