"""Contracts shared by the Picker's snapshot renderer and native regions."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Protocol, TypedDict, TypeVar, cast, overload

from rich.text import Text
from textual.widget import Widget

from .deferred_row import DeferredRow
from .engine_helpers import VRow, _size_mb, fit
from .source_read_notices import ReadFeedback, worktree_read_feedback

Stop = tuple[str, int]
Pin = tuple[str, int]
Record = Mapping[str, object]
RenderLine = Text | DeferredRow
ColumnSpec = tuple[str, str, int, str, int]
FittedColumns = Sequence[Sequence[str | int]]
_WidgetT = TypeVar("_WidgetT", bound=Widget)


class QueryWidget(Protocol):
    @overload
    def __call__(self, selector: str, /) -> Widget: ...
    @overload
    def __call__(self, selector: str, expect_type: type[_WidgetT], /) -> _WidgetT: ...


class RenderSelection(Protocol):
    @property
    def ids(self) -> set[str]: ...

    def toggle(self, item: str) -> bool: ...


class RenderRow(Protocol):
    text: RenderLine
    stop: Stop | list[Stop] | None
    kind: str | None
    data: object
    alt: bool
    pin_band: Pin | None
    pin_section: Pin | None


class AddRow(Protocol):
    def __call__(
        self,
        text: RenderLine,
        stop: Stop | list[Stop] | None = None,
        kind: str | None = None,
        data: object = None,
        new_section: str | None = None,
    ) -> RenderRow: ...


class PickerView(Protocol):
    def build(self, add: AddRow, width: int, sel: Stop) -> None: ...
    def build_chrome(self, add: AddRow, width: int, sel: Stop) -> None: ...
    def build_data(self, add: AddRow, width: int, sel: Stop) -> None: ...


class WorktreesView(PickerView, Protocol):
    def build_data(
        self, add: AddRow, width: int, sel: Stop, *, deferred: bool = False,
    ) -> None: ...
    def notice_lines(self) -> list[Text]: ...
    def _row_text(
        self, rec: Record, li: int, sel: Stop, width: int, lcols: FittedColumns,
        preview: None, preview_ids: None, alt: bool = False,
    ) -> Text: ...
    def _detail_line(self, rec: Record, width: int, alt: bool = False) -> Text: ...


class FrameSegments(TypedDict):
    W: int
    header: list[Text]
    chrome: list[Text]
    body: list[Text]
    footer: list[Text]


# Bind the legacy helpers to the shapes consumed by both render paths.
make_row = cast(Callable[[RenderLine, Stop | list[Stop] | None, str | None, object], RenderRow], VRow)
fit_columns = cast(Callable[[Sequence[ColumnSpec], int, str, int], FittedColumns], fit)
size_mb = cast(Callable[[Record], int], _size_mb)
read_feedback = cast(Callable[[object], list[ReadFeedback]], worktree_read_feedback)
