from agent_dispatch.worktree_status_relay import board_fields_for_task


def test_worktree_relay_keeps_downstream_uncertainty_separate_from_git() -> None:
    fields = board_fields_for_task(
        {"repo": "example/repo", "target_worktree": "wt1"},
        {"fetched_at": 995.0, "poll_interval_seconds": 10.0, "bundle": {"facts": {
            "git_state": {"confirmed": True, "value": {"state": "completed"}},
            "downstream_obligations": {
                "confirmed": False, "value": {"label": "MERGED*", "unknown": True},
            },
        }}},
        now=1000.0,
    )
    status = fields["worktree_status"]
    assert isinstance(status, dict)
    assert status["status"] == "partially unconfirmed"
    assert '"state": "completed"' in status["body"]
    assert '"label": "MERGED*"' in status["body"]
