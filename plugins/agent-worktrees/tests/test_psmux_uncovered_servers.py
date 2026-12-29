"""Uncovered PSMux processes still block observation, even if identified."""

from collections.abc import Iterator
from pathlib import Path
import time
from typing import NoReturn

import pytest

from agent_remote_driver import mux_inventory as reader
from agent_remote_driver import mux_process_identity
from agent_remote_driver import windows_mux_processes as native
from agent_remote_driver.mux_observation_types import ObservationUnavailable as MuxObservationUnavailable

_GENERIC = "A live mux server is missing its registration: pid "


@pytest.mark.parametrize("replacement", [False, True])
def test_uncovered_warm_launch_server_reports_provenance_and_stays_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replacement: bool,
) -> None:
    servers = {303: "3003"}
    if replacement:
        servers[202] = "2002"
        (tmp_path / "__warm__.pid").write_text("202:2002", encoding="ascii")
        (tmp_path / "__warm__.port").write_text("12345", encoding="ascii")
        (tmp_path / "__warm__.key").write_text("a" * 16, encoding="ascii")
        monkeypatch.setattr(reader, "_query", lambda *_a: ("__warm__", 0, 202))
    monkeypatch.setattr(native, "servers", lambda: servers)
    monkeypatch.setattr(mux_process_identity, "process_start_time", servers.get)
    monkeypatch.setattr(
        mux_process_identity, "command_line",
        lambda _pid: '"C:\\Program Files\\psmux.exe"\t"server" "-s" "__warm__" \t',
    )
    with pytest.raises(MuxObservationUnavailable) as caught:
        reader.observe(data_dir=tmp_path)
    message = str(caught.value)
    assert message.startswith(_GENERIC + "303 (launched with 'server -s __warm__'")
    assert ("another registered '__warm__' server is pid 202" in message) is replacement
    assert "claimed session missing its registration" in message
    assert "inspect the process and its children" in message
    assert "superseded" not in message.lower()
    assert "Stop-Process" not in message


def test_mixed_uncovered_servers_only_label_warm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    servers = {303: "3003", 404: "4004"}
    commands = {303: "psmux.exe server -s __warm__", 404: "psmux.exe server -s wt-rogue"}
    monkeypatch.setattr(native, "servers", lambda: servers)
    monkeypatch.setattr(mux_process_identity, "process_start_time", servers.get)
    monkeypatch.setattr(mux_process_identity, "command_line", commands.__getitem__)
    with pytest.raises(MuxObservationUnavailable) as caught:
        reader.observe(data_dir=tmp_path)
    assert str(caught.value) == (
        _GENERIC
        + "303 (launched with 'server -s __warm__'; may be an orphan standby or a claimed session "
        "missing its registration); pid 404; inspect each uncovered server process and its children "
        "to confirm it is not hosting active work before taking recovery action"
    )


@pytest.mark.parametrize(("exhaust_after_checks", "expected_inspected"), [(0, []), (1, [303])])
def test_uncovered_server_classification_respects_observation_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exhaust_after_checks: int,
    expected_inspected: list[int],
) -> None:
    servers = {303: "3003", 404: "4004"}
    inspected: list[int] = []
    # _observe calls time.monotonic() once to compute deadline (start=100.0, deadline=105.0),
    # then _registrations skips scanning when empty (registrations has no files), then
    # _uncovered_servers_detail checks time.monotonic() before each missing PID.
    # Use a controlled clock that advances past the deadline after the requested number of checks.
    calls = 0

    def fake_monotonic() -> float:
        nonlocal calls
        calls += 1
        if calls == 1:
            return 100.0
        # Calls >= 2 happen inside _uncovered_servers_detail (after _remaining in _registrations if any)
        # Keep calls <= 1 + exhaust_after_checks within budget, then exceed deadline=105.0.
        return 101.0 if calls <= 1 + exhaust_after_checks else 106.0

    def classify(pid: int, _start_time: str) -> str | None:
        inspected.append(pid)
        return "__warm__"

    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    monkeypatch.setattr(native, "servers", lambda: servers)
    monkeypatch.setattr(native, "classify_uncovered_server", classify)
    with pytest.raises(MuxObservationUnavailable) as caught:
        reader.observe(data_dir=tmp_path)
    assert inspected == expected_inspected
    message = str(caught.value)
    if not expected_inspected:
        assert message == _GENERIC + "303, 404"
    else:
        assert "pid 303 (launched with 'server -s __warm__'" in message
        assert "; pid 404;" in message


@pytest.mark.parametrize("command", [
    "psmux.exe -L ns server -s __warm__",
    "psmux.exe server -s __warm__ --extra",
    "psmux.exe server -s wt-rogue",
    "psmux.exe server\n-s __warm__",
    "psmux.exe server -s __warm__\N{NO-BREAK SPACE}",
])
def test_inexact_warm_command_keeps_generic_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str,
) -> None:
    monkeypatch.setattr(native, "servers", lambda: {303: "3003", 404: "4004"})
    monkeypatch.setattr(mux_process_identity, "process_start_time", {303: "3003", 404: "4004"}.get)
    monkeypatch.setattr(mux_process_identity, "command_line", lambda _pid: command)
    assert native.classify_uncovered_server(303, "3003") is None
    with pytest.raises(MuxObservationUnavailable) as caught:
        reader.observe(data_dir=tmp_path)
    assert str(caught.value) == _GENERIC + "303, 404"


@pytest.mark.parametrize(("identities", "expected_reads"), [(("3004",), 0), (("3003", "3004"), 1)])
def test_recycled_pid_keeps_generic_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, identities: tuple[str, ...], expected_reads: int,
) -> None:
    start_times: Iterator[str] = iter(identities)
    command_reads: list[int] = []

    def read_command(pid: int) -> str:
        command_reads.append(pid)
        return "psmux.exe server -s __warm__"

    monkeypatch.setattr(native, "servers", lambda: {303: "3003"})
    monkeypatch.setattr(mux_process_identity, "process_start_time", lambda _pid: next(start_times))
    monkeypatch.setattr(mux_process_identity, "command_line", read_command)
    assert native.classify_uncovered_server(303, "3003") is None
    assert command_reads == [303] * expected_reads
    start_times = iter(identities)
    command_reads.clear()
    with pytest.raises(MuxObservationUnavailable) as caught:
        reader.observe(data_dir=tmp_path)
    assert str(caught.value) == _GENERIC + "303"
    assert command_reads == [303] * expected_reads


@pytest.mark.parametrize("error", [OSError, AttributeError, RuntimeError, ValueError])
def test_unreadable_command_keeps_generic_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[Exception],
) -> None:
    def unreadable(_pid: int) -> NoReturn:
        raise error("native command line unavailable")

    monkeypatch.setattr(native, "servers", lambda: {303: "3003"})
    monkeypatch.setattr(mux_process_identity, "process_start_time", lambda _pid: "3003")
    monkeypatch.setattr(mux_process_identity, "command_line", unreadable)
    with pytest.raises(MuxObservationUnavailable) as caught:
        reader.observe(data_dir=tmp_path)
    assert str(caught.value) == _GENERIC + "303"
