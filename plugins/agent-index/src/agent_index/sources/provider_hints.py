"""Typed v1 hints on the negotiated external changed-discovery boundary."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, BinaryIO

from agent_index.indexing.change_hints import ChangeHints
from agent_index.sources.base import FileEntry
from agent_index.sources.delta import AcquisitionPage, SourceDelta
from agent_index.sources.provider_acquisition import parse_acquisition_unit
from agent_index.sources.provider_delta import DeltaDeclaration, parse_declaration, parse_delta
from agent_index.sources.provider_snapshot import validate_cli_tokens

if TYPE_CHECKING:
    from agent_index.sources.providers import CliSourceConnector

MAX_HINT_BYTES = 65536


def validate_hint_scope(
    hints: ChangeHints, source: str, declaration: DeltaDeclaration,
) -> None:
    """Bind the complete typed claim to the selected executing connector."""
    if type(hints) is not ChangeHints:
        raise ValueError("External provider requires change-hints v1")
    if not declaration.change_hints_available:
        raise ValueError("External provider change-hints v1 not negotiated")
    if hints.scope != (source, declaration.family, declaration.account):
        raise ValueError("Change hints do not match requested source/family/account")


def encode_hint_request(
    hints: ChangeHints, source: str, declaration: DeltaDeclaration,
) -> str:
    validate_hint_scope(hints, source, declaration)
    payload = hints.to_json()
    if len(payload.encode("utf-8")) > MAX_HINT_BYTES:
        raise ValueError("Change-hints request exceeds 65536 bytes")
    return payload


def read_hint_request(
    stream: BinaryIO, source: str, declaration: DeltaDeclaration,
) -> ChangeHints:
    """Provider-side bounded stdin decoder; call before backend acquisition."""
    payload = stream.read(MAX_HINT_BYTES + 1)
    if len(payload) > MAX_HINT_BYTES:
        raise ValueError("Change-hints request exceeds 65536 bytes")
    hints = ChangeHints.from_json(payload.decode("utf-8", errors="strict"))
    validate_hint_scope(hints, source, declaration)
    return hints


def parse_hint_response(
    data: object, declaration: DeltaDeclaration,
    parse_entries: Callable[[Any, str], list[FileEntry]],
    hints: ChangeHints, last_commit: str | None, *, paged: bool,
) -> SourceDelta | AcquisitionPage:
    """Validate intent, polling base and capability before decoding any entries."""
    if not isinstance(data, dict) or type(data.get("change_hints_version")) is not int or (
        data["change_hints_version"] != 1
    ):
        raise ValueError("Hint response requires change_hints_version 1")
    echo = parse_declaration(data, declaration.family)
    if not declaration.change_hints_available or echo is None or (
        not echo.change_hints_available
    ) or (paged and (
        not declaration.hint_acquisition_page_available
        or not echo.hint_acquisition_page_available
    )):
        raise ValueError("Hint response requires negotiated hint capability scope echo")
    if ChangeHints.from_dict(data.get("change_hints")) != hints:
        raise ValueError("Hint response must retain the entire change-hints claim")
    if "commit" not in data or data["commit"] != last_commit:
        raise ValueError("Hint response must preserve the original polling checkpoint")
    if paged:
        return parse_acquisition_unit(data, declaration, parse_entries)
    if data.get("cursor") is not None:
        raise ValueError("Flat hinted delta cannot contain an acquisition continuation cursor")
    return parse_delta(data, declaration, parse_entries)


class ProviderHints:
    """Bind optional callables without changing ordinary connector identities."""

    def __init__(self, connector: CliSourceConnector) -> None:
        self.connector = connector

    def _acquire(
        self, hints: ChangeHints, last_commit: str | None,
        *, paged: bool, cursor: str | None = None,
        cancel_check: Callable[[], None] | None = None,
    ) -> SourceDelta | AcquisitionPage:
        from agent_index.sources.providers import ProviderError

        connector = self.connector
        if cancel_check is not None:
            cancel_check()
        declaration = connector._declaration
        if declaration is None or not declaration.change_hints_available:
            raise ProviderError("change-hints v1 not negotiated")
        if paged and not declaration.hint_acquisition_page_available:
            raise ProviderError("hint acquisition-page v1 not negotiated")
        payload = encode_hint_request(hints, connector._source, declaration)
        validate_cli_tokens(last_commit, cursor)
        AcquisitionPage(SourceDelta(commit=last_commit), cursor).validate(declaration.family)
        args = (
            *(("--acquisition-page-version", "1") if paged else ()),
            *((f"--last-commit={last_commit}",) if last_commit is not None else ()),
            *((f"--cursor={cursor}",) if cursor is not None else ()),
        )
        data = connector._run(
            "content-discover-changed", "--source", connector._source,
            "--delta-version", "1", "--change-hints-version", "1", *args,
            input_text=payload, cancel_check=cancel_check,
        )
        try:
            return parse_hint_response(
                data, declaration, connector._entries, hints, last_commit, paged=paged,
            )
        except ValueError as exc:
            raise ProviderError(f"content-domain provider returned invalid hinted delta: {exc}") from exc

    def discover(
        self, hints: ChangeHints, last_commit: str | None,
        *, cancel_check: Callable[[], None] | None = None,
    ) -> SourceDelta:
        result = self._acquire(hints, last_commit, paged=False, cancel_check=cancel_check)
        assert isinstance(result, SourceDelta)
        return result

    def discover_page(
        self, hints: ChangeHints, last_commit: str | None, cursor: str | None,
        *, cancel_check: Callable[[], None] | None = None,
    ) -> AcquisitionPage:
        result = self._acquire(
            hints, last_commit, paged=True, cursor=cursor, cancel_check=cancel_check,
        )
        assert isinstance(result, AcquisitionPage)
        return result


setattr(ProviderHints.discover, "change_hints_versions", (1,))
setattr(ProviderHints.discover_page, "change_hints_versions", (1,))
setattr(ProviderHints.discover_page, "acquisition_page_versions", (1,))
