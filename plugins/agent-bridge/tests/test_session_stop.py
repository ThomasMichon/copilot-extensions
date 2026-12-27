"""Cooperative ``agent-bridge stop``: phases, grace, ``--force`` and idempotence."""

from __future__ import annotations

import argparse
import json
import time
from typing import Any

import pytest

from agent_bridge import __main__ as m
from agent_bridge import session_stop
from agent_bridge.client import BridgeClientError


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


class _Fake:
    """A session whose status evolves as the fake clock advances.

    ``timeline`` maps a time to the session record from then on; ``None`` is
    a session the bridge no longer knows."""

    def __init__(
        self, clock: _Clock, timeline: dict[int, dict[str, Any] | None], *,
        queued: bool = False, stop_error: BridgeClientError | None = None,
        withdraw_error: BridgeClientError | None = None,
    ) -> None:
        self.clock, self.timeline = clock, sorted(timeline.items())
        self.queued, self.stop_error, self.withdraw_error = queued, stop_error, withdraw_error
        self.calls: list[tuple[str | bool | int, ...]] = []
        self.pending: list[dict[str, Any]] = []
        self.stopped = False

    def get_session(self, sid: str) -> dict[str, Any]:
        if self.stopped:
            return {"status": "stopped"}
        record = [rec for at, rec in self.timeline if at <= self.clock.t][-1]
        if record is None:
            raise BridgeClientError(404, "gone")
        return dict(record)

    def submit_prompt(self, sid: str, prompt: str, *, queue: bool = False, **_kw: Any) -> dict[str, Any]:
        self.calls.append(("submit", prompt, queue))
        if self.queued:
            self.pending.append({"id": 9})
            return {"queued": True, "queue_id": 9, "position": 1}
        return {"turn_index": 0}

    supports_cooperative_stop = True

    def daemon_supports(self, _version: int) -> bool:
        return self.supports_cooperative_stop

    def submit_stop_notice(self, sid: str, prompt: str) -> dict[str, Any]:
        return self.submit_prompt(sid, prompt, queue=True)

    def list_pending_queue(self, sid: str) -> list[dict[str, Any]]:
        return [p for p in self.pending if not self._dispatched()]

    def _dispatched(self) -> bool:
        record = [rec for at, rec in self.timeline if at <= self.clock.t][-1]
        return bool(record and record.get("dispatched"))

    def remove_pending_prompt(self, sid: str, qid: int) -> None:
        self.calls.append(("withdraw", qid))
        if self.withdraw_error:
            raise self.withdraw_error
        self.pending = [p for p in self.pending if p["id"] != qid]

    def stop_session(self, sid: str, *, force: bool = False, reap_host: bool = False) -> None:
        self.calls.append(("stop", force, reap_host))
        if self.stop_error:
            raise self.stop_error
        self.stopped = True


def _run(fake: _Fake, clock: _Clock, **kw: Any) -> dict[str, Any]:
    return session_stop.run_stop(fake, "s1", clock=clock, sleep=clock.sleep, poll=1.0, **kw)


def _phases(result: dict[str, Any]) -> list[str]:
    return [p["phase"] for p in result["phases"]]


def test_an_idle_agent_acknowledges_then_is_stopped() -> None:
    clock = _Clock()
    fake = _Fake(clock, {0: {"status": "idle", "turn_count": 2},
                         1: {"status": "running", "turn_count": 3},
                         5: {"status": "idle", "turn_count": 3}})
    result = _run(fake, clock, grace=30)
    assert _phases(result) == ["requested", "acknowledged", "provider_stopped", "confirmed"]
    assert result["outcome"] == "stopped" and result["acknowledged"] is True
    assert result["notice"] == {"queued": False, "queue_id": None, "withdrawn": False}
    assert fake.calls[0] == ("submit", session_stop.STOP_NOTICE, True)
    assert fake.calls[-1] == ("stop", False, False)
    assert clock.t < 30  # stopped at the acknowledgement, not at the deadline


def test_a_busy_turn_is_never_interrupted_the_notice_waits_for_it() -> None:
    clock = _Clock()
    fake = _Fake(clock, {0: {"status": "running", "turn_count": 4},
                         # the running turn ends at 6; the queued notice is dispatched
                         6: {"status": "running", "turn_count": 5, "dispatched": True},
                         9: {"status": "idle", "turn_count": 5, "dispatched": True}}, queued=True)
    result = _run(fake, clock, grace=60)
    assert result["acknowledged"] is True and result["notice"]["queued"] is True
    assert ("stop", False, False) in fake.calls
    stop_at = fake.calls.index(("stop", False, False))
    assert stop_at == len(fake.calls) - 1 and clock.t >= 9  # only after the boundary


def test_idle_before_the_queued_notice_ran_is_not_an_acknowledgement() -> None:
    """The running turn ended but the notice is still queued: not acknowledged."""
    clock = _Clock()
    fake = _Fake(clock, {0: {"status": "running", "turn_count": 4},
                         3: {"status": "idle", "turn_count": 4}}, queued=True)
    result = _run(fake, clock, grace=10)
    assert result["acknowledged"] is False


def test_another_prompt_queued_ahead_running_is_not_an_acknowledgement() -> None:
    """A turn ran (turn_count moved) and the session settled, but it was an
    earlier queued prompt: the notice is still pending."""
    clock = _Clock()
    fake = _Fake(clock, {0: {"status": "running", "turn_count": 4},
                         3: {"status": "idle", "turn_count": 5}}, queued=True)
    result = _run(fake, clock, grace=10)
    assert result["acknowledged"] is False and result["notice"]["withdrawn"] is True


def test_an_agent_that_ignores_the_notice_is_stopped_after_the_grace_and_the_notice_withdrawn() -> None:
    clock = _Clock()
    fake = _Fake(clock, {0: {"status": "running", "turn_count": 1}}, queued=True)
    result = _run(fake, clock, grace=10)
    assert result["outcome"] == "stopped" and result["acknowledged"] is False
    assert result["notice"]["withdrawn"] is True and ("withdraw", 9) in fake.calls
    assert _phases(result) == ["requested", "provider_stopped", "confirmed"]
    assert clock.t >= 10


def test_a_session_that_disappears_during_the_grace_is_still_stopped_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The queue snapshot 404s before the status read sees the session gone."""
    clock = _Clock()
    fake = _Fake(clock, {0: {"status": "running", "turn_count": 1}, 2: None}, queued=True,
                 withdraw_error=BridgeClientError(404, "gone"))

    def queue(sid: str) -> list[dict[str, Any]]:
        if clock.t >= 2:
            raise BridgeClientError(404, f"Session {sid} not found")
        return list(fake.pending)

    monkeypatch.setattr(fake, "list_pending_queue", queue)
    fake.stop_error = BridgeClientError(404, "gone")
    result = _run(fake, clock, grace=60)
    assert result["outcome"] == "stopped" and result["acknowledged"] is False
    assert clock.t < 60  # it didn't wait out the grace for a session that is gone


def test_a_notice_dispatched_just_before_withdrawal_is_tolerated() -> None:
    clock = _Clock()
    fake = _Fake(clock, {0: {"status": "running", "turn_count": 1}}, queued=True,
                 withdraw_error=BridgeClientError(404, "gone"))
    result = _run(fake, clock, grace=5)
    assert result["outcome"] == "stopped" and result["notice"]["withdrawn"] is False


def test_an_archived_read_only_record_is_already_stopped() -> None:
    clock = _Clock()
    fake = _Fake(clock, {0: {"status": "ended", "read_only": True}})
    result = _run(fake, clock, grace=30)
    assert result["outcome"] == "already_stopped" and fake.calls == []


def test_a_session_archived_after_the_stop_is_confirmed_promptly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _Clock()
    fake = _Fake(clock, {0: {"status": "idle", "turn_count": 0}, 1: {"status": "ended", "read_only": True}})

    def stop(sid: str, **_kw: Any) -> None:
        clock.t = 1  # the bridge archives the session as it stops
        raise BridgeClientError(404, "gone")

    monkeypatch.setattr(fake, "stop_session", stop)
    result = _run(fake, clock, confirm_timeout=30)
    assert result["outcome"] == "stopped" and clock.t < 5


def test_grace_against_a_daemon_without_cooperative_stop_refuses_before_any_notice() -> None:
    """An older daemon may hand the notice to a successor without naming it, or
    resume a just-stopped session: neither can be detected, so --grace refuses."""
    clock = _Clock()
    fake = _Fake(clock, {0: {"status": "idle", "turn_count": 1}})
    fake.supports_cooperative_stop = False
    result = _run(fake, clock, grace=30)
    assert result["outcome"] == "refused_unsupported" and "restart it" in result["error"]
    assert fake.calls == []  # neither a notice nor a stop


def test_a_concurrent_stop_makes_the_notice_a_no_op_not_a_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _Clock()
    fake = _Fake(clock, {0: {"status": "idle", "turn_count": 1}})

    def refused(sid: str, prompt: str) -> dict[str, Any]:
        fake.calls.append(("submit", prompt, True))
        raise BridgeClientError(409, f"{session_stop.SESSION_STOPPED}: Session {sid} is stopped")

    monkeypatch.setattr(fake, "submit_stop_notice", refused)
    result = _run(fake, clock, grace=30)
    assert result["outcome"] == "already_stopped" and [c[0] for c in fake.calls] == ["submit"]


def test_the_cli_exits_69_when_cooperative_stop_is_unsupported(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_bridge import session_lifecycle_cli as lc

    clock = _Clock()
    fake = _Fake(clock, {0: {"status": "idle", "turn_count": 1}})
    fake.supports_cooperative_stop = False
    with pytest.raises(SystemExit) as exc:
        lc._cmd_stop_phased(fake, argparse.Namespace(session_id="s1", grace=5.0, force=False,
                                                      reap_host=False, json=True))
    assert exc.value.code == session_stop.STOP_UNSUPPORTED_EXIT == 69
    assert json.loads(capsys.readouterr().out)["outcome"] == "refused_unsupported"


def test_force_skips_the_notice_and_the_grace() -> None:
    clock = _Clock()
    fake = _Fake(clock, {0: {"status": "running", "turn_count": 1}})
    result = _run(fake, clock, grace=60, force=True)
    assert [c[0] for c in fake.calls] == ["stop"] and fake.calls[0] == ("stop", True, False)
    assert result["notice"] is None and result["acknowledged"] is None and clock.t == 0


def test_a_fractional_grace_is_never_overslept() -> None:
    clock = _Clock()
    fake = _Fake(clock, {0: {"status": "running", "turn_count": 1}}, queued=True)
    _run(fake, clock, grace=0.25)
    assert clock.t <= 0.25 + 1e-9  # a 1-second poll is capped to what's left


def test_a_zero_grace_still_sends_the_notice() -> None:
    clock = _Clock()
    fake = _Fake(clock, {0: {"status": "running", "turn_count": 1}}, queued=True)
    result = _run(fake, clock, grace=0)
    assert fake.calls[0] == ("submit", session_stop.STOP_NOTICE, True)
    assert result["acknowledged"] is False and result["notice"]["withdrawn"] is True
    assert result["outcome"] == "stopped"


def test_idle_in_the_gap_between_dequeue_and_turn_start_is_not_an_acknowledgement() -> None:
    """The notice is popped before its turn is marked running: a read in that gap
    sees an idle session (an earlier prompt moved turn_count) and no queued
    notice. Only a later poll that finds the notice's turn settled counts."""
    clock = _Clock()
    fake = _Fake(clock, {0: {"status": "running", "turn_count": 4},
                         3: {"status": "idle", "turn_count": 5, "dispatched": True},  # the gap
                         4: {"status": "running", "turn_count": 6, "dispatched": True},
                         8: {"status": "idle", "turn_count": 6, "dispatched": True}}, queued=True)
    result = _run(fake, clock, grace=60)
    assert result["acknowledged"] is True and clock.t >= 8


def test_a_missing_session_is_an_idempotent_no_op() -> None:
    clock = _Clock()
    fake = _Fake(clock, {0: None})
    result = _run(fake, clock, grace=60)
    assert result["outcome"] == "already_stopped" and _phases(result) == ["confirmed"]
    assert fake.calls == []


@pytest.mark.parametrize("unconfirmed", (False, True))
def test_a_stopped_record_is_not_proof_the_host_has_settled(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], unconfirmed: bool,
) -> None:
    clock = _Clock()
    client = _Fake(
        clock, {0: {"status": "stopped"}},
        stop_error=(
            BridgeClientError(409, "stop_unconfirmed: Host has not reattached")
            if unconfirmed else None
        ),
    )
    code, out, _ = _cli(monkeypatch, capsys, client, ["--json", "stop", "s1", "--grace", "60"])
    assert code == (session_stop.STOP_UNCONFIRMED_EXIT if unconfirmed else 0)
    assert json.loads(out)["outcome"] == ("unconfirmed" if unconfirmed else "stopped")
    assert [call[0] for call in client.calls] == ["stop"]


def test_a_background_task_blocks_a_non_forced_stop() -> None:
    clock = _Clock()
    fake = _Fake(clock, {0: {"status": "idle", "turn_count": 0}},
                 stop_error=BridgeClientError(409, "background tasks are running"))
    result = _run(fake, clock)
    assert result["outcome"] == "refused_busy" and "background" in result["error"]


def test_without_grace_no_notice_is_sent() -> None:
    clock = _Clock()
    fake = _Fake(clock, {0: {"status": "idle", "turn_count": 0}})
    result = _run(fake, clock)
    assert [c[0] for c in fake.calls] == ["stop"]
    assert _phases(result) == ["requested", "provider_stopped", "confirmed"]


def test_a_stop_that_never_takes_is_unconfirmed(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock()
    fake = _Fake(clock, {0: {"status": "idle", "turn_count": 0}})
    monkeypatch.setattr(fake, "stop_session", lambda sid, **kw: None)
    result = _run(fake, clock, confirm_timeout=5)
    assert result["outcome"] == "unconfirmed"


# -- the CLI -----------------------------------------------------------------


def _cli(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fake: _Fake, argv: list[str],
) -> tuple[object, str, str]:
    monkeypatch.setattr(m, "_get_client", lambda: fake)
    monkeypatch.setattr(time, "sleep", fake.clock.sleep)
    monkeypatch.setattr(time, "monotonic", fake.clock)
    args = m.build_parser().parse_args(argv)
    code: object = 0
    try:
        args.func(args)
    except SystemExit as exc:
        code = exc.code
    output = capsys.readouterr()
    return code, output.out, output.err


def test_cli_json_prints_one_phased_document(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    fake = _Fake(_Clock(), {0: {"status": "idle", "turn_count": 0}})
    code, out, _ = _cli(monkeypatch, capsys, fake, ["--json", "stop", "s1"])
    doc = json.loads(out)
    assert code == 0 and doc["outcome"] == "stopped" and _phases(doc)[-1] == "confirmed"


def test_cli_busy_stop_exits_75(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    fake = _Fake(_Clock(), {0: {"status": "idle", "turn_count": 0}},
                 stop_error=BridgeClientError(409, "background tasks are running"))
    code, _, err = _cli(monkeypatch, capsys, fake, ["stop", "s1", "--grace", "0"])
    assert code == 75 and "background tasks" in err


def test_cli_grace_reports_phases_in_text(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    fake = _Fake(_Clock(), {0: {"status": "running", "turn_count": 1}}, queued=True)
    code, out, _ = _cli(monkeypatch, capsys, fake, ["stop", "s1", "--grace", "3"])
    assert code == 0
    assert "requested" in out and "stopped anyway" in out and "[OK] Session s1 stopped" in out


@pytest.mark.parametrize("grace", ["nan", "inf", "-1", "soon"])
def test_cli_rejects_a_grace_that_could_never_time_out(grace: str) -> None:
    with pytest.raises(SystemExit) as exc:
        m.build_parser().parse_args(["stop", "s1", "--grace", grace])
    assert exc.value.code == 2


def test_a_session_gone_before_the_notice_is_still_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock()
    fake = _Fake(clock, {0: {"status": "idle", "turn_count": 0}, 1: None},
                 stop_error=BridgeClientError(404, "gone"))

    def gone(sid: str, prompt: str, **_kw: Any) -> dict[str, Any]:
        clock.t = 1
        raise BridgeClientError(404, f"Session {sid} not found")

    monkeypatch.setattr(fake, "submit_prompt", gone)
    result = _run(fake, clock, grace=30)
    assert result["outcome"] == "stopped" and result["acknowledged"] is False


def test_plain_stop_is_unchanged(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[tuple[str, bool, bool]] = []

    class Bare:  # the legacy path needs only stop_session
        def stop_session(self, sid: str, *, force: bool = False, reap_host: bool = False) -> None:
            calls.append((sid, force, reap_host))

    monkeypatch.setattr(m, "_get_client", lambda: Bare())
    m._cmd_stop(argparse.Namespace(session_id="abc", force=False, reap_host=False))
    assert calls == [("abc", False, False)] and capsys.readouterr().out == "[OK] Session abc stopped\n"


def test_a_session_whose_client_isnt_running_is_still_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A crashed (not stopped) session can't take the notice, but it still needs
    the provider stop -- never a false already_stopped."""
    clock = _Clock()
    fake = _Fake(clock, {0: {"status": "idle", "turn_count": 1}})

    def not_running(sid: str, prompt: str) -> dict[str, Any]:
        raise BridgeClientError(409, f"{session_stop.SESSION_NOT_RUNNING}: Session {sid} has no running client")

    monkeypatch.setattr(fake, "submit_stop_notice", not_running)
    result = _run(fake, clock, grace=30)
    assert result["outcome"] == "stopped" and result["acknowledged"] is False
    assert ("stop", False, False) in fake.calls


def test_a_re_enqueued_notice_copy_is_withdrawn_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """A drain that popped the notice, failed to submit it and re-enqueued it
    under a new id leaves the original id 404: the copy must still go."""
    clock = _Clock()
    fake = _Fake(clock, {0: {"status": "running", "turn_count": 1}}, queued=True)
    removed: list[int] = []

    def remove(sid: str, qid: int) -> None:
        if qid == 9:
            raise BridgeClientError(404, "gone")
        removed.append(qid)

    monkeypatch.setattr(fake, "remove_pending_prompt", remove)
    monkeypatch.setattr(fake, "list_pending_queue", lambda sid: [
        {"id": 12, "prompt": session_stop.STOP_NOTICE},
        {"id": 13, "prompt": "an unrelated follow-up"},
    ])
    result = _run(fake, clock, grace=2)
    assert removed == [12] and result["notice"]["withdrawn"] is True
