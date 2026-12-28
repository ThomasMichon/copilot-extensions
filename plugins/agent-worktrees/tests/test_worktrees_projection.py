"""Storage-only acceptance for the independently addressable current roster."""

from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, NoReturn, cast

import pytest

from agent_worktrees import worktrees_projection as projection
from agent_worktrees.worktrees_projection_index import ProjectionError, ProjectionUnavailable


def _row(wid: str = "worktree-one", **extra: Any) -> dict[str, Any]:
    return {"id": wid, "state": "wip", "title": "Current task", **extra}


def test_fact_only_publication_reuses_complete_identity_and_filter_indexes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "current.sqlite3"
    store = projection.WorktreesProjection(path)
    first = _row(status="active", platform="windows", checkout_present=True)
    store.publish("project", [first], observed_at=1)
    monkeypatch.setattr(
        projection, "SelectionIndex", lambda _: pytest.fail("unchanged identity index rebuilt"),
    )
    monkeypatch.setattr(
        type(store._projects["project"].index), "persist",
        lambda *a: pytest.fail("unchanged identity index rewritten"),
    )
    second = {**first, "state": "merged"}
    store.publish("project", [second], observed_at=2)
    assert store.read("project", worktree_id="one")["worktrees"] == [second]
    assert projection.read_advisory(
        path, "project", status_filter="active", platform_filter="windows",
        include_missing=False,
    )["worktrees"] == [second]


def test_cold_and_restarted_live_reads_are_explicitly_unready(tmp_path: Path) -> None:
    path = tmp_path / "current.sqlite3"
    store = projection.WorktreesProjection(path)
    with pytest.raises(ProjectionUnavailable):
        store.read("project")
    assert not path.exists()
    store.publish("project", [_row()], observed_at=10)
    store.close()
    restarted = projection.WorktreesProjection(path)
    with pytest.raises(ProjectionUnavailable):
        restarted.read("project")
    assert projection.read_advisory(path, "project")["projection"]["quality"] == "advisory"
    with pytest.raises(ProjectionUnavailable):
        projection.read_advisory(tmp_path / "missing.sqlite3", "project")
    assert not (tmp_path / "missing.sqlite3").exists()


def test_message_field_rollback_refuses_expanded_advisory_but_can_publish_legacy_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "current.sqlite3"
    current = projection.WorktreesProjection(path)
    current.publish("project", [_row(message_activity={
        "version": 1, "last_message_at": "2026-11-07T01:00:00Z",
    })], observed_at=1)
    assert projection.read_advisory(path, "project")["worktrees"][0]["message_activity"]["version"] == 1
    monkeypatch.setattr(projection, "ROW_FIELDS", projection.ROW_FIELDS - {"message_activity"})
    monkeypatch.setattr(projection, "_OBJECT_FIELDS", projection._OBJECT_FIELDS - {"message_activity"})
    with pytest.raises(ProjectionError, match="undeclared"):
        projection.read_advisory(path, "project")
    legacy = projection.WorktreesProjection(path)
    legacy.activate(expected_generation=current.generation)
    legacy.publish("project", [_row()], observed_at=2)
    assert projection.read_advisory(path, "project")["worktrees"] == [_row()]


def test_publication_is_atomic_replaces_deletes_and_preserves_project_isolation(tmp_path: Path) -> None:
    path = tmp_path / "current.sqlite3"
    store = projection.WorktreesProjection(path)
    store.publish("project", [_row("one"), _row("two")], observed_at=10)
    store.publish("other", [_row("three")], observed_at=11)
    store.publish("project", [_row("one", state="merged")], observed_at=12)
    live = store.read("project")
    assert live["worktrees"] == [_row("one", state="merged")]
    assert live["projection"]["revision"] == 2
    assert live["projection"]["observed_at"] == 12
    assert live["projection"]["quality"] == "current"
    assert store.read("project", worktree_id="two")["worktrees"] == []
    advisory = projection.read_advisory(path, "project")
    assert advisory["worktrees"] == live["worktrees"]
    assert advisory["projection"] == {**live["projection"], "quality": "advisory"}
    assert store.read("other")["worktrees"] == [_row("three")]
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT count(*) FROM worktrees_projection_row").fetchone()[0] == 2


def test_invalid_replacement_never_replaces_last_complete_publication(tmp_path: Path) -> None:
    path = tmp_path / "current.sqlite3"
    store = projection.WorktreesProjection(path)
    store.publish("project", [_row()], observed_at=1)
    with pytest.raises(ProjectionError, match="duplicate"):
        store.publish("project", [_row(), _row()], observed_at=2)
    assert store.read("project")["projection"]["revision"] == 1
    assert projection.read_advisory(path, "project")["projection"]["revision"] == 1


def test_inputs_and_results_cannot_mutate_published_state(tmp_path: Path) -> None:
    store = projection.WorktreesProjection(tmp_path / "current.sqlite3")
    row = _row(closure={"eligibility": {"safe": False}})
    store.publish("project", [row], observed_at=1)
    row["closure"]["eligibility"]["safe"] = True
    first = store.read("project")
    first["worktrees"][0]["closure"]["eligibility"]["safe"] = True
    assert store.read("project")["worktrees"][0]["closure"]["eligibility"]["safe"] is False


@pytest.mark.parametrize("field", ["resources", "prs", "sessions", "handoffs", "journal"])
def test_history_is_not_a_current_row_field(tmp_path: Path, field: str) -> None:
    store = projection.WorktreesProjection(tmp_path / "current.sqlite3")
    extra: dict[str, Any] = {field: []}
    with pytest.raises(ProjectionError):
        store.publish("project", [_row(**extra)], observed_at=1)
    with pytest.raises(ProjectionError):
        store.publish("project", [_row(closure={field: []})], observed_at=1)


@pytest.mark.parametrize("extra", [
    {"title": "x" * (projection.MAX_TEXT_BYTES + 1)},
    {"live_session_ids": ["s"] * (projection.MAX_COLLECTION_ITEMS + 1)},
    {"closure": {"a": {"b": {"c": {"d": {"e": {"f": {"g": 0}}}}}}}},
    {"ahead": float("inf")},
    {"ahead": 2**63},
    {"state": []},
    {"dirty": "false"},
    {"dirty": object()},
])
def test_schema_bounds_refuse_instead_of_truncating(tmp_path: Path, extra: dict[str, Any]) -> None:
    store = projection.WorktreesProjection(tmp_path / "current.sqlite3")
    with pytest.raises(ProjectionError):
        store.publish("project", [_row(**extra)], observed_at=1)


def test_point_reads_decode_one_slot_independent_of_unrelated_roster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "current.sqlite3"
    store = projection.WorktreesProjection(path)
    store.publish("project", [_row()] + [_row(f"other-{i}") for i in range(1100)], observed_at=1)
    decoded: list[tuple[str, int]] = []
    original = projection._decode_row

    def counted(wid: str, payload: str, **kwargs: Any) -> dict[str, Any]:
        decoded.append((wid, len(payload.encode("utf-8"))))
        return original(wid, payload, **kwargs)

    monkeypatch.setattr(projection, "_decode_row", counted)
    assert store.read("project", worktree_id="worktree-one")["worktrees"] == [_row()]
    assert projection.read_advisory(
        path, "project", worktree_id="worktree-one",
    )["worktrees"] == [_row()]
    assert decoded == [("worktree-one", decoded[0][1])] * 2
    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE worktrees_projection_row SET payload=? WHERE worktree_id LIKE 'other-%'",
            ("not current JSON",),
        )
    assert projection.read_advisory(
        path, "project", worktree_id="worktree-one",
    )["worktrees"] == [_row()]


def test_durable_oversize_and_identity_corruption_are_explicit(tmp_path: Path) -> None:
    path = tmp_path / "current.sqlite3"
    store = projection.WorktreesProjection(path)
    store.publish("project", [_row()], observed_at=1)
    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE worktrees_projection_row SET payload=?",
            ("x" * (projection.MAX_ROW_BYTES + 1),),
        )
    with pytest.raises(ProjectionError, match="byte bound"):
        projection.read_advisory(path, "project", worktree_id="worktree-one")
    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE worktrees_projection_row SET payload=?", (json.dumps(_row("wrong")),),
        )
    with pytest.raises(ProjectionError, match="identity mismatch"):
        projection.read_advisory(path, "project", worktree_id="worktree-one")


def test_failed_durability_does_not_publish_partial_live_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "current.sqlite3"
    store = projection.WorktreesProjection(path)
    store.publish("project", [_row()], observed_at=1)

    def refused(*args: Any, **kwargs: Any) -> NoReturn:
        raise sqlite3.OperationalError("writer unavailable")

    monkeypatch.setattr(sqlite3, "connect", refused)
    with pytest.raises(sqlite3.OperationalError):
        store.publish("project", [_row(state="merged")], observed_at=2)
    assert store.read("project")["worktrees"] == [_row()]
    assert store.read("project")["projection"]["revision"] == 1


def test_closed_publisher_cannot_accept_or_serve_new_current_rows(tmp_path: Path) -> None:
    store = projection.WorktreesProjection(tmp_path / "current.sqlite3")
    store.publish("project", [_row()], observed_at=1)
    store.close()
    with pytest.raises(ProjectionUnavailable):
        store.publish("project", [_row()], observed_at=2)
    with pytest.raises(ProjectionUnavailable):
        store.read("project")


def test_incomplete_durable_roster_is_not_an_empty_success(tmp_path: Path) -> None:
    path = tmp_path / "current.sqlite3"
    store = projection.WorktreesProjection(path)
    store.publish("project", [_row()], observed_at=1)
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM worktrees_projection_row")
    with pytest.raises(ProjectionError, match="incomplete"):
        projection.read_advisory(path, "project")
    store.publish("project", [], observed_at=2)
    assert projection.read_advisory(path, "project")["worktrees"] == []
    assert projection.read_advisory(path, "project")["projection"]["roster_count"] == 0


def test_total_row_byte_bound_is_not_just_a_field_size_bound(tmp_path: Path) -> None:
    store = projection.WorktreesProjection(tmp_path / "current.sqlite3")
    row = _row()
    scalar_fields = projection.ROW_FIELDS - (
        projection._BOOL_FIELDS | projection._INT_FIELDS | projection._NUMBER_FIELDS |
        projection._OBJECT_FIELDS | projection._ARRAY_FIELDS | {"id"}
    )
    row.update({field: "x" * projection.MAX_TEXT_BYTES for field in scalar_fields})
    with pytest.raises(ProjectionError, match="byte bound"):
        store.publish("project", [row], observed_at=1)


def test_slow_persistence_never_holds_the_current_read_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = projection.WorktreesProjection(tmp_path / "current.sqlite3")
    store.publish("project", [_row()], observed_at=1)
    entered = threading.Event()
    release = threading.Event()
    connect = sqlite3.connect

    def slow_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        entered.set()
        if not release.wait(2):
            raise AssertionError("publisher was not released")
        return cast(sqlite3.Connection, connect(*args, **kwargs))

    monkeypatch.setattr(sqlite3, "connect", slow_connect)
    with ThreadPoolExecutor(max_workers=1) as executor:
        published = executor.submit(
            store.publish, "project", [_row(state="merged")], observed_at=2,
        )
        try:
            assert entered.wait(2)
            assert store.read("project", worktree_id="worktree-one")["worktrees"] == [_row()]
        finally:
            release.set()
        published.result(timeout=2)
    assert store.read("project")["worktrees"] == [_row(state="merged")]


def test_filters_precede_exact_and_unique_suffix_selection(tmp_path: Path) -> None:
    path = tmp_path / "current.sqlite3"
    store = projection.WorktreesProjection(path)
    rows = [
        _row("one-tail", status="active", platform="windows", checkout_present=True),
        _row("two-tail", status="merged", platform="linux", checkout_present=True),
        _row("tail", status="active", platform="linux", checkout_present=False),
    ]
    store.publish("project", rows, observed_at=1)
    for read in (store.read, lambda project, **kw: projection.read_advisory(path, project, **kw)):
        assert read("project", worktree_id="tail")["worktrees"] == [rows[2]]
        assert read(
            "project", worktree_id="tail", platform_filter="windows",
        )["worktrees"] == rows[:1]
        assert read(
            "project", worktree_id="tail", status_filter="merged",
        )["worktrees"] == rows[1:2]
        assert read(
            "project", platform_filter="linux", include_missing=False,
        )["worktrees"] == rows[1:2]
        with pytest.raises(ProjectionError, match="Ambiguous short ID"):
            read("project", worktree_id="tail", include_missing=False)
        assert read("project", status_filter="unknown")["worktrees"] == []
        assert read("project", worktree_id="missing")["worktrees"] == []


def test_semantic_archives_are_not_default_members_or_suffix_collisions(tmp_path: Path) -> None:
    path = tmp_path / "current.sqlite3"
    store = projection.WorktreesProjection(path)
    rows = [
        _row("active-tail", status="active", checkout_present=True),
        _row("archived-tail", status="archived", checkout_present=True),
        _row("archived-gone", status="archived", checkout_present=False),
        _row("active-gone", status="active", checkout_present=False),
        _row("archived-unknown", status="archived"),
    ]
    store.publish("project", rows, observed_at=1)
    try:
        for read in (store.read, lambda project, **kw: projection.read_advisory(path, project, **kw)):
            result = read("project", include_missing=False)
            assert result["worktrees"] == rows[:1]
            assert result["projection"]["selected_count"] == 1
            assert result["projection"]["roster_count"] == len(rows)
            assert read("project", include_missing=False, worktree_id="tail")["worktrees"] == rows[:1]
            assert read("project", include_missing=False, status_filter="archived")["worktrees"] == []
            assert read("project", status_filter="archived")["worktrees"] == rows[1:3] + rows[4:]
            assert read("project", worktree_id="archived-tail")["worktrees"] == rows[1:2]
            assert read("project")["worktrees"] == rows
    finally:
        store.close()


def test_codename_is_case_sensitive_and_ambiguity_precedes_filters(tmp_path: Path) -> None:
    path = tmp_path / "current.sqlite3"
    store = projection.WorktreesProjection(path)
    rows = [
        _row("one", codename="quiet-knob", status="active"),
        _row("two", codename="quiet-knob", status="merged"),
        _row("three", codename="Quiet-Knob", status="active"),
    ]
    store.publish("project", rows, observed_at=1)
    for read in (store.read, lambda project, **kw: projection.read_advisory(path, project, **kw)):
        with pytest.raises(ProjectionError, match="Ambiguous codename"):
            read("project", codename="quiet-knob", status_filter="active")
        assert read("project", codename="Quiet-Knob")["worktrees"] == rows[2:]
        assert read("project", codename="Quiet-Knob", status_filter="merged")["worktrees"] == []
        assert read("project", codename="QUIET-KNOB")["worktrees"] == []
        assert read("project", worktree_id="one", codename="quiet-knob")["worktrees"] == rows[:1]


def test_unknown_checkout_presence_is_unready_not_silently_dropped(tmp_path: Path) -> None:
    path = tmp_path / "current.sqlite3"
    store = projection.WorktreesProjection(path)
    rows = [
        _row("unknown", status="active"),
        _row("known", status="merged", checkout_present=True),
    ]
    store.publish("project", rows, observed_at=1)
    for read in (store.read, lambda project, **kw: projection.read_advisory(path, project, **kw)):
        with pytest.raises(ProjectionUnavailable, match="checkout presence"):
            read("project", include_missing=False)
        assert read(
            "project", include_missing=False, status_filter="merged",
        )["worktrees"] == rows[1:]


def test_replacement_removes_stale_codenames_suffixes_and_filters(tmp_path: Path) -> None:
    path = tmp_path / "current.sqlite3"
    store = projection.WorktreesProjection(path)
    store.publish(
        "project", [_row("old-tail", codename="old-name", status="merged")], observed_at=1,
    )
    new = _row("new-tail", codename="new-name", status="active", checkout_present=True)
    store.publish("project", [new], observed_at=2)
    for read in (store.read, lambda project, **kw: projection.read_advisory(path, project, **kw)):
        assert read("project", codename="old-name")["worktrees"] == []
        assert read("project", status_filter="merged")["worktrees"] == []
        assert read("project", worktree_id="old-tail")["worktrees"] == []
        assert read("project", worktree_id="tail")["worktrees"] == [new]


def test_indexed_selectors_do_not_visit_or_decode_unrelated_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "current.sqlite3"
    store = projection.WorktreesProjection(path)
    target = _row("prefix-target", codename="quiet-knob", status="active", platform="windows")
    store.publish("project", [target] + [
        _row(f"other-{i}", status="merged", platform="linux") for i in range(1100)
    ], observed_at=1)
    decoded: list[str] = []
    original = projection._decode_row

    def counted(wid: str, payload: str, **kwargs: Any) -> dict[str, Any]:
        decoded.append(wid)
        return original(wid, payload, **kwargs)

    class PointOnly(dict[str, str]):
        def __iter__(self) -> NoReturn:
            raise AssertionError("point read enumerated the roster")

        def items(self) -> NoReturn:
            raise AssertionError("point read enumerated the roster")

    publication = store._projects["project"]
    object.__setattr__(publication, "rows", PointOnly(publication.rows))
    monkeypatch.setattr(projection, "_decode_row", counted)
    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE worktrees_projection_row SET payload='invalid' "
            "WHERE worktree_id LIKE 'other-%'",
        )
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT worktree_id FROM worktrees_projection_selector "
            "WHERE project=? AND scope=? AND selector=?", ("project", "codename", "quiet-knob"),
        ).fetchall()
        assert any("SEARCH" in entry[3] and "INDEX" in entry[3] for entry in plan)
        assert not any("SCAN" in entry[3] for entry in plan)
    for read in (store.read, lambda project, **kw: projection.read_advisory(path, project, **kw)):
        selectors: tuple[dict[str, Any], ...] = (
            {"worktree_id": "target"}, {"codename": "quiet-knob"},
        )
        for selector in selectors:
            assert read(
                "project", status_filter="active", platform_filter="windows", **selector,
            )["worktrees"] == [target]
    assert decoded == ["prefix-target"] * 4


def test_ambiguous_selector_diagnostics_are_bounded(tmp_path: Path) -> None:
    path = tmp_path / "current.sqlite3"
    store = projection.WorktreesProjection(path)
    store.publish("project", [_row(f"other-{i}-tail") for i in range(1100)], observed_at=1)
    for read in (store.read, lambda project, **kw: projection.read_advisory(path, project, **kw)):
        with pytest.raises(ProjectionError, match="matches 1100") as caught:
            read("project", worktree_id="tail")
        assert len(str(caught.value).encode("utf-8")) < 512


def test_only_explicit_generation_handover_can_replace_the_durable_writer(tmp_path: Path) -> None:
    path = tmp_path / "current.sqlite3"
    first = projection.WorktreesProjection(path)
    first.publish("project", [_row()], observed_at=1)
    replacement = projection.WorktreesProjection(path)
    with pytest.raises(ProjectionUnavailable, match="generation changed"):
        replacement.publish("project", [_row(state="merged")], observed_at=2)
    assert projection.read_advisory(path, "project")["worktrees"] == [_row()]
    replacement.activate(expected_generation=first.generation)
    with pytest.raises(ProjectionUnavailable, match="not published"):
        replacement.read("project")
    replacement.publish("project", [_row(state="merged")], observed_at=2)
    with pytest.raises(ProjectionUnavailable, match="superseded"):
        first.publish("project", [_row(state="dirty")], observed_at=3)
    with pytest.raises(ProjectionUnavailable):
        first.read("project")
    assert replacement.read("project")["worktrees"] == [_row(state="merged")]
    assert (
        projection.read_advisory(path, "project")["projection"]["generation"]
        == replacement.generation
    )


def test_late_owner_cannot_reclaim_or_reuse_a_successor_generation(tmp_path: Path) -> None:
    path = tmp_path / "current.sqlite3"
    first = projection.WorktreesProjection(path)
    first.activate()
    replacement = projection.WorktreesProjection(path)
    replacement.activate(expected_generation=first.generation)
    with pytest.raises(ProjectionUnavailable, match="superseded"):
        first.activate(expected_generation=replacement.generation)
    duplicate = projection.WorktreesProjection(path, generation=replacement.generation)
    with pytest.raises(ProjectionError, match="new generation"):
        duplicate.activate(expected_generation=replacement.generation)
    replacement.publish("project", [_row()], observed_at=1)
    replacement.activate()
    assert replacement.read("project")["projection"]["revision"] == 1


def test_advisory_read_never_claims_publication_ownership(tmp_path: Path) -> None:
    path = tmp_path / "current.sqlite3"
    store = projection.WorktreesProjection(path)
    store.publish("project", [_row()], observed_at=1)
    with sqlite3.connect(path) as conn:
        before = conn.execute("SELECT * FROM worktrees_projection_owner").fetchall()
    projection.read_advisory(path, "project", worktree_id="one")
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT * FROM worktrees_projection_owner").fetchall() == before


def test_maintain_storage_reclaims_freelist_atomically_and_stops_on_supersession(
    tmp_path: Path,
) -> None:
    # 1. Brand-new database enables auto_vacuum=INCREMENTAL at creation without VACUUM.
    path = tmp_path / "incremental.sqlite3"
    first = projection.WorktreesProjection(path)
    first.activate()
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2

    # 2. Deleting publish marks maintenance pending without reclaiming inside publish();
    # maintain_storage(vacuum_pages=200) reclaims the full 200-page budget atomically.
    big_rows = [
        _row(id=f"wt-incremental-worktree-id-{i:04d}", summary="x" * 2048)
        for i in range(300)
    ]
    first.publish("project", big_rows, observed_at=1)
    first.publish("project", [_row(id="wt-keep-0001")], observed_at=2)
    with sqlite3.connect(path) as conn:
        pre_free = conn.execute("PRAGMA freelist_count").fetchone()[0]
    assert pre_free >= 400

    # Unelected maintenance refuses without touching the freelist.
    assert first.maintain_storage(authority_check=lambda: False, vacuum_pages=200) is False
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA freelist_count").fetchone()[0] == pre_free

    # Cheap should_yield cancellation mid-loop rolls back without committing partial mutations.
    yields = iter([False, False, False, True])
    assert first.maintain_storage(
        authority_check=lambda: True,
        should_yield=lambda: next(yields, True),
        vacuum_pages=200,
    ) is False
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA freelist_count").fetchone()[0] == pre_free

    # Elected maintenance reclaims the bounded 200-page budget atomically while invoking
    # full authority validation only at batch boundaries and before commit (not per page).
    authority_calls = 0

    def _counted_authority() -> bool:
        nonlocal authority_calls
        authority_calls += 1
        return True

    assert first.maintain_storage(
        authority_check=_counted_authority,
        should_yield=lambda: False,
        vacuum_pages=200,
        max_duration_s=5.0,
    ) is True
    assert authority_calls <= 3
    with sqlite3.connect(path) as conn:
        post_free = conn.execute("PRAGMA freelist_count").fetchone()[0]
    assert pre_free - post_free >= 200

    # 3. Ownership replacement before maintain_storage() detects supersession under
    # BEGIN IMMEDIATE and leaves the successor's database untouched.
    successor = projection.WorktreesProjection(path)
    successor.activate(expected_generation=first.generation, authority_check=lambda: True)
    with sqlite3.connect(path) as conn:
        before_superseded = conn.execute("PRAGMA freelist_count").fetchone()[0]
    assert first.maintain_storage(authority_check=lambda: True, vacuum_pages=200) is False
    assert first.superseded is True
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA freelist_count").fetchone()[0] == before_superseded

    # 4. Legacy auto_vacuum=NONE databases never run an unbounded full VACUUM live.
    legacy_path = tmp_path / "legacy.sqlite3"
    legacy = projection.WorktreesProjection(legacy_path)
    legacy.publish("project", big_rows[:100], observed_at=1)
    legacy.publish("project", [_row(id="wt-keep-0001")], observed_at=2)
    with sqlite3.connect(legacy_path) as conn:
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
    assert legacy.maintain_storage(authority_check=lambda: True) is False
    with sqlite3.connect(legacy_path) as conn:
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0


def test_differential_index_persist_matches_full_rebuild_across_add_move_and_remove(
    tmp_path: Path,
) -> None:
    diff_path = tmp_path / "diff.sqlite3"
    full_path = tmp_path / "full.sqlite3"
    diff_store = projection.WorktreesProjection(diff_path, wire_platform="windows")
    diff_store.activate()

    base_rows = [
        _row(id=f"wt-shared-suffix-{i:02d}", codename=f"code-{i:02d}", status="active",
             platform="windows", checkout_present=True)
        for i in range(6)
    ]
    diff_store.publish("project", base_rows, observed_at=1)

    # Step 1: move one row active->finalized, checkout_present True->False, add a new archived row,
    # remove one row, and change a codename (exercises every diff branch).
    mutated_rows = [
        {**base_rows[0], "status": "finalized", "checkout_present": False},
        {**base_rows[1], "codename": "renamed-code"},
        *base_rows[2:5],
        _row(id="wt-shared-suffix-99", codename="code-99", status="archived",
             platform="windows", checkout_present=False),
    ]
    prepared = diff_store.prepare("project", mutated_rows, observed_at=2)
    assert prepared.index_diff is not None
    diff_store.publish_prepared(prepared)

    # Compare every durable index table against a fresh full-replace publication of mutated_rows.
    full_store = projection.WorktreesProjection(full_path, wire_platform="windows")
    full_store.activate()
    full_store.publish("project", mutated_rows, observed_at=2)

    with sqlite3.connect(diff_path) as dconn, sqlite3.connect(full_path) as fconn:
        for table, order in (
            ("worktrees_projection_scope", "project, scope"),
            ("worktrees_projection_member", "project, scope, worktree_id"),
            ("worktrees_projection_selector", "project, scope, selector"),
        ):
            assert dconn.execute(f"SELECT * FROM {table} ORDER BY {order}").fetchall() == (
                fconn.execute(f"SELECT * FROM {table} ORDER BY {order}").fetchall()
            )

    # Verify unchanged-row fast path preserves exact v1/v2 observations and semantic revisions.
    rev_before = diff_store.read("project", worktree_id="wt-shared-suffix-02", contract_version=2)
    diff_store.publish("project", mutated_rows, observed_at=3)
    rev_after = diff_store.read("project", worktree_id="wt-shared-suffix-02", contract_version=2)
    assert rev_after["worktrees"] == rev_before["worktrees"]
    assert rev_after["observations"] == rev_before["observations"]

    # Three-step closure sequence: without computed_at -> with computed_at -> without computed_at
    # must NOT reuse stale computed_at in live or durable results.
    closure_store = projection.WorktreesProjection(tmp_path / "closure.sqlite3", wire_platform="windows")
    closure_store.activate()
    no_ts = _row(id="wt-closure", closure={"state": "ready"})
    with_ts = _row(id="wt-closure", closure={"state": "ready", "computed_at": "2026-12-08T00:00:00Z"})
    closure_store.publish("project", [no_ts], observed_at=1)
    closure_store.publish("project", [with_ts], observed_at=2)
    live_with = closure_store.read("project", worktree_id="wt-closure", contract_version=2)
    assert live_with["observations"][0]["derivations"]["closure"]["computed_at"] == "2026-12-08T00:00:00Z"
    closure_store.publish("project", [no_ts], observed_at=3)
    live_removed = closure_store.read("project", worktree_id="wt-closure", contract_version=2)
    durable_removed = projection.read_advisory(
        tmp_path / "closure.sqlite3", "project", worktree_id="wt-closure", contract_version=2,
    )
    assert "derivations" not in live_removed["observations"][0]
    assert "derivations" not in durable_removed["observations"][0]
    assert "computed_at" not in closure_store.read("project", worktree_id="wt-closure")["worktrees"][0]["closure"]


def test_published_ids_returns_exact_ids_without_decoding_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = projection.WorktreesProjection(tmp_path / "ids.sqlite3", wire_platform="linux")
    store.activate()
    with pytest.raises(ProjectionUnavailable):
        store.published_ids("project")

    store.publish("project", [_row(id="wt-a"), _row(id="wt-b")], observed_at=1)
    monkeypatch.setattr(
        projection,
        "_decode_row",
        lambda *a, **kw: pytest.fail("published_ids must not JSON-decode rows"),
    )
    assert store.published_ids("project") == frozenset({"wt-a", "wt-b"})

    prepared = store.prepare_incremental(
        "project", changed_rows=[_row(id="wt-c")], removed_ids=["wt-a"], observed_at=2,
    )
    store.publish_prepared(prepared)
    assert store.published_ids("project") == frozenset({"wt-b", "wt-c"})

    store.close()
    with pytest.raises(ProjectionUnavailable):
        store.published_ids("project")


def test_prepare_single_encode_with_wire_platform_and_reused_iterator_dict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = projection.WorktreesProjection(tmp_path / "wire.sqlite3", wire_platform="wsl")
    store.activate()
    orig_encode = projection._encode_row
    encode_calls = 0

    def counting_encode(row: dict[str, object]) -> tuple[str, str]:
        nonlocal encode_calls
        encode_calls += 1
        return orig_encode(row)

    monkeypatch.setattr(projection, "_encode_row", counting_encode)

    # Iterator mutates and reuses the same dict instance across yields;
    # rows omit 'platform' so wire_platform adds it via _validate_wire.
    def reusing_rows(observed_at: float) -> Any:
        buf: dict[str, object] = {}
        for wid in ("wt-1", "wt-2"):
            buf.clear()
            buf.update(_row(id=wid, fact_provenance={
                "record": {"quality": "current", "observed_at": observed_at},
            }))
            buf.pop("platform", None)
            yield buf

    store.publish("project", reusing_rows(1.0), observed_at=1.0)
    assert encode_calls == 2  # once per row, never a redundant second _encode_row(wire_row)

    encode_calls = 0
    store.publish("project", reusing_rows(2.0), observed_at=2.0)
    assert encode_calls == 2
    res = store.read("project", contract_version=2)
    assert {r["id"] for r in res["worktrees"]} == {"wt-1", "wt-2"}
    assert all(r["platform"] == "wsl" for r in res["worktrees"])

    # Iterative _bounded still rejects multi-byte UTF-8 overflow, nesting > MAX_DEPTH,
    # non-finite floats, int64 overflow, and history keys.
    with pytest.raises(ProjectionError, match="text bound"):
        projection._bounded({"k": "\u2603" * 1500})  # 4500 UTF-8 bytes > 4096
    with pytest.raises(ProjectionError, match="nesting bound"):
        nested: dict[str, object] = {"leaf": 1}
        for _ in range(projection.MAX_DEPTH):
            nested = {"n": nested}
        projection._bounded(nested)
    with pytest.raises(ProjectionError, match="non-finite"):
        projection._bounded({"x": float("nan")})
    with pytest.raises(ProjectionError, match="integer bound"):
        projection._bounded({"x": 2**63})
    with pytest.raises(ProjectionError, match="historical"):
        projection._bounded({"history": []})


