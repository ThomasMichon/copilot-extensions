"""Strictly typed tests for monotonic per-pane terminal tombstones and installation binding."""

from __future__ import annotations

from pathlib import Path

import pytest

from worktree_manager import mux_mapping_registry as mappings
from worktree_manager import pane_lifecycle


def test_fast_end_before_start_rejects_delayed_same_pane_and_preserves_siblings(
    tmp_path: Path,
) -> None:
    installation = pane_lifecycle.installation_identity(tmp_path)

    # Fast exit for pane %4 arrives before any async start completes.
    end_result = pane_lifecycle.admit(
        "end",
        root=tmp_path,
        expected_installation=installation,
        project="example",
        worktree_id="worktree",
        mux_session="wt-worktree",
        session_incarnation="$9:456",
        pane_id="%4",
        exit_code=1,
        record_terminal_tombstone=True,
    )
    assert end_result["result"]["applied"] is True
    assert end_result["result"]["reason"] == "terminal-tombstone"

    # Delayed async start for exited pane %4 is rejected.
    delayed_same = pane_lifecycle.admit(
        "start",
        root=tmp_path,
        expected_installation=None,
        project="example",
        worktree_id="worktree",
        mux_session="wt-worktree",
        session_incarnation="$9:456",
        pane_id="%4",
        worktree_path=str(tmp_path),
        mux_bin="psmux",
    )
    assert delayed_same["result"] == {"applied": False, "reason": "incumbent-tombstone"}

    # Delayed async start for a STILL-LIVE sibling pane %5 in the same incarnation succeeds,
    # while keeping %4's dead tombstone intact.
    sibling_start = pane_lifecycle.admit(
        "start",
        root=tmp_path,
        expected_installation=None,
        project="example",
        worktree_id="worktree",
        mux_session="wt-worktree",
        session_incarnation="$9:456",
        pane_id="%5",
        worktree_path=str(tmp_path),
        mux_bin="psmux",
    )
    assert sibling_start["result"]["applied"] is True
    stored = mappings.get_mapping("example", "worktree", root=tmp_path, strict=True)
    assert stored is not None
    assert stored["live"] is True
    by_pane = {pane["pane_id"]: pane["live"] for pane in stored["panes"]}
    assert by_pane == {"%4": False, "%5": True}

    # A fast end for unregistered sibling %6 while %5 is live records %6 dead without killing %5.
    sibling_end = pane_lifecycle.admit(
        "end",
        root=tmp_path,
        expected_installation=installation,
        project="example",
        worktree_id="worktree",
        mux_session="wt-worktree",
        session_incarnation="$9:456",
        pane_id="%6",
        exit_code=2,
        record_terminal_tombstone=True,
    )
    assert sibling_end["result"]["applied"] is True
    assert sibling_end["result"]["reason"] == "terminal-tombstone"
    stored_after = mappings.get_mapping("example", "worktree", root=tmp_path, strict=True)
    assert stored_after is not None and stored_after["live"] is True
    assert {pane["pane_id"]: pane["live"] for pane in stored_after["panes"]} == {
        "%4": False, "%5": True, "%6": False,
    }


def test_delayed_older_incarnation_end_cannot_overwrite_newer_successor_tombstone(
    tmp_path: Path,
) -> None:
    installation = pane_lifecycle.installation_identity(tmp_path)

    # Newer successor incarnation ($2:2000) records its terminal tombstone.
    newer = pane_lifecycle.admit(
        "end",
        root=tmp_path,
        expected_installation=installation,
        project="example",
        worktree_id="worktree",
        mux_session="wt-worktree",
        session_incarnation="$2:2000",
        pane_id="%2",
        exit_code=0,
        record_terminal_tombstone=True,
    )
    assert newer["result"]["applied"] is True

    # Older predecessor incarnation ($1:1000) arriving late must NOT overwrite $2:2000.
    older = pane_lifecycle.admit(
        "end",
        root=tmp_path,
        expected_installation=installation,
        project="example",
        worktree_id="worktree",
        mux_session="wt-worktree",
        session_incarnation="$1:1000",
        pane_id="%1",
        exit_code=9,
        record_terminal_tombstone=True,
    )
    assert older["result"]["applied"] is False
    assert older["result"]["reason"] == "session_mismatch"
    stored = mappings.get_mapping("example", "worktree", root=tmp_path, strict=True)
    assert stored is not None
    assert stored["session_incarnation"] == "$2:2000"
    assert stored["observed_end"]["exit_code"] == 0


    # Same-timestamp predecessor ($1:2000) arriving late must NOT overwrite successor ($2:2000).
    same_ts_older = pane_lifecycle.admit(
        "end",
        root=tmp_path,
        expected_installation=installation,
        project="example",
        worktree_id="worktree",
        mux_session="wt-worktree",
        session_incarnation="$1:2000",
        pane_id="%1",
        exit_code=7,
        record_terminal_tombstone=True,
    )
    assert same_ts_older["result"]["applied"] is False
    assert same_ts_older["result"]["reason"] == "session_mismatch"
    stored_same_ts = mappings.get_mapping("example", "worktree", root=tmp_path, strict=True)
    assert stored_same_ts is not None
    assert stored_same_ts["session_incarnation"] == "$2:2000"
    assert stored_same_ts["observed_end"]["exit_code"] == 0


def test_terminal_tombstone_flag_never_waives_original_installation_binding(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="original installation"):
        pane_lifecycle.admit(
            "end",
            root=tmp_path,
            expected_installation=None,
            project="example",
            worktree_id="worktree",
            mux_session="wt-worktree",
            session_incarnation="$9:456",
            pane_id="%4",
            exit_code=0,
            record_terminal_tombstone=True,
        )
