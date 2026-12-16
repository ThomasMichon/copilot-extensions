# Bounded fixture/import correction - 2026-12-15

[Process Slot Ownership](../README.md) |
[Detailed validation evidence](../cache-validation.md)

Reconciled the additive row/health/session expectations without rewriting
historical fixtures or loosening exact comparisons. Restored current queued
answer and cleanup/expiry capture coverage. The bounded affected selection
passed 175 cases and collected both capture modules successfully; 1,268 other
capture cases were deselected, not claimed executed.

Subsequent review fixes pin complete wire JSON types, preserve Bridge/Driver
facade identity, separate original capture validation from live selection, and
exercise the shared publication validator. The final cache/contract selection
passes 138 cases; all eight changed Python files pass both strict type targets.
The seventeen synthetic checkpoint/publication cases run through the required
unit export; the manual lane also compares the release-excluded on-disk packet.

Whole-tree registry hash/closure drift remains a separate recorded failure in
the detailed evidence. The eighth amendment clause and wider parent ownership,
native settlement and authorized adoption gates stay open.
