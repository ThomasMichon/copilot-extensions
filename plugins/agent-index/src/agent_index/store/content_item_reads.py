"""Content-item reads, with complete failure-propagating reads for derived artifacts."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from .repo_filter import _sql_str
from .source_layout import source_read

if TYPE_CHECKING:
    from .content_store import ChunkRecord

log = logging.getLogger(__name__)


class _ContentItemReadsMixin:
    if TYPE_CHECKING:
        def _get_or_create_table(self) -> Any: ...

    @source_read
    def get_chunks_for_file(
        self, source: str, file_path: str, *, strict: bool = False,
    ) -> list[ChunkRecord]:
        """Read line-ordered chunks; strict reads require the complete item."""
        from .content_store import ChunkRecord, _decode_metadata

        table = self._get_or_create_table()
        predicate = (
            f"source = '{_sql_str(source)}' AND file_path = '{_sql_str(file_path)}'"
        )
        try:
            count = table.count_rows(predicate) if strict else 10000
            if count == 0:
                return []
            rows = table.search().where(predicate).limit(count).to_list()
            if strict and len(rows) != count:
                raise RuntimeError("Incomplete file chunk read")
        except Exception:
            if strict:
                raise
            log.warning("File chunk read failed", exc_info=True)
            return []
        rows.sort(key=lambda r: (r.get("line_start", 0), r.get("line_end", 0)))
        return [
            ChunkRecord(
                chunk_id=r["chunk_id"],
                source=r["source"],
                file_path=r["file_path"],
                chunk_type=r.get("chunk_type", ""),
                language=r.get("language", ""),
                content=r.get("content", ""),
                content_hash=r.get("content_hash", ""),
                line_start=r.get("line_start", 0),
                line_end=r.get("line_end", 0),
                metadata=_decode_metadata(r.get("metadata")),
            )
            for r in rows
        ]

    @source_read
    def all_item_chunk_meta(
        self, *, strict: bool = False,
    ) -> dict[tuple[str, str], list[tuple[str, str, int, int]]]:
        """Bulk-read line-ordered chunk metadata for every item in one scan.

        Returns ``{(source, file_path): [(chunk_id, content_hash, line_start, line_end), ...]}``.
        Selects only metadata columns (omitting ``content`` and ``metadata``) so
        offline clustering avoids N+1 per-file LanceDB queries.
        """
        from collections import defaultdict

        table = self._get_or_create_table()
        cols = [
            "chunk_id",
            "source",
            "file_path",
            "content_hash",
            "line_start",
            "line_end",
        ]
        grouped: dict[tuple[str, str], list[tuple[str, str, int, int]]] = defaultdict(list)
        try:
            total = table.count_rows()
            if total == 0:
                return {}
            scanned = 0
            query = table.search().select(cols).limit(total)
            to_batches = getattr(query, "to_batches", None)
            if callable(to_batches):
                for batch in to_batches():
                    n = batch.num_rows
                    scanned += n
                    cids = batch.column("chunk_id").to_pylist()
                    srcs = batch.column("source").to_pylist()
                    paths = batch.column("file_path").to_pylist()
                    hashes = batch.column("content_hash").to_pylist()
                    starts = batch.column("line_start").to_pylist()
                    ends = batch.column("line_end").to_pylist()
                    for cid, src, fpath, chash, lstart, lend in zip(
                        cids, srcs, paths, hashes, starts, ends, strict=True,
                    ):
                        if cid is None or src is None or fpath is None:
                            if strict:
                                raise RuntimeError("Incomplete content item enumeration")
                            continue
                        grouped[(src, fpath)].append((
                            cid,
                            chash or "",
                            0 if lstart is None else int(lstart),
                            0 if lend is None else int(lend),
                        ))
            else:
                rows = query.to_list()
                scanned = len(rows)
                for r in rows:
                    cid = r.get("chunk_id")
                    src = r.get("source")
                    fpath = r.get("file_path")
                    if cid is None or src is None or fpath is None:
                        if strict:
                            raise RuntimeError("Incomplete content item enumeration")
                        continue
                    grouped[(src, fpath)].append((
                        cid,
                        r.get("content_hash") or "",
                        int(r.get("line_start") or 0),
                        int(r.get("line_end") or 0),
                    ))
            if strict and scanned != total:
                raise RuntimeError("Incomplete content item enumeration")
        except Exception:
            if strict:
                raise
            log.warning("Bulk item metadata scan failed", exc_info=True)
            return {}
        for chunks in grouped.values():
            chunks.sort(key=lambda item: (item[2], item[3]))
        return dict(grouped)

    @source_read
    def distinct_items(self, *, strict: bool = False) -> list[tuple[str, str]]:
        """Read distinct item identities; strict reads never mask partial input."""
        table = self._get_or_create_table()
        try:
            total = table.count_rows()
            if total == 0:
                return []
            rows = table.search().select(["source", "file_path"]).limit(total).to_list()
            if strict and (len(rows) != total or any(
                row.get("source") is None or row.get("file_path") is None for row in rows
            )):
                raise RuntimeError("Incomplete content item enumeration")
        except Exception:
            if strict:
                raise
            log.warning("Distinct item scan failed", exc_info=True)
            return []
        return sorted({
            (row["source"], row["file_path"]) for row in rows
            if row.get("source") is not None and row.get("file_path") is not None
        })
