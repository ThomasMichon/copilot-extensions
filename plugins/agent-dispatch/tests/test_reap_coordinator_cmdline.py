"""Coordinator command-line matching and install-home scoped reaping."""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock

import pytest

import agent_dispatch.reap as reap_mod
from agent_dispatch.reap import (
    _LEASED_BOOTSTRAP,
    CoordProc,
    _Census,
    _confirmed_gone_or_reused,
    _iter_proc,
    _scan_ps,
    _scan_win,
    _split_cmdline,
    coordinator_install_dir,
    is_coordinator_cmdline,
    parse_ps_output,
    parse_win_output,
    reap_superseded_coordinators,
)

_MARKER = "agent_dispatch_install_dir="

# An argument vector rendered so it splits back exactly: the Windows command
# line, or what /proc/<pid>/cmdline is turned into on POSIX.
_EXACT = subprocess.list2cmdline if os.name == "nt" else shlex.join


def _kept(argv: list[str]) -> bool:
    """Whether an exact (faithfully quoted) vector is recognized as a coordinator."""
    return is_coordinator_cmdline(_EXACT(argv))


def test_matches_when_install_option_names_agent_dispatch_directory() -> None:
    # Windows launches add -X agent_dispatch_install_dir=<root>; a Manager-owned
    # root ends in "agent-dispatch" and must not be mistaken for the program.
    assert is_coordinator_cmdline(
        r"C:\py\python.exe -X agent_dispatch_install_dir=C:\h\apps\agent-dispatch "
        "-m agent_dispatch serve --host 127.0.0.1"
    )
    assert not is_coordinator_cmdline(
        r"C:\py\python.exe -X agent_dispatch_install_dir=C:\h\apps\agent-dispatch "
        "-m agent_dispatch supervise serve"
    )


@pytest.mark.parametrize("cmdline", [
    # Another module whose own arguments mention the coordinator.
    r"python.exe -X agent_dispatch_install_dir=C:\h\apps\agent-dispatch "
    "-m unrelated agent_dispatch serve",
    "python -m unrelated agent_dispatch serve",
    # Inline code, alone or inside a short-option cluster.
    "python -c pass agent_dispatch serve",
    "python -cpass agent_dispatch serve",
    "python -Bc pass agent_dispatch serve",
    "python -X agent_dispatch_install_dir=/h -c pass -m agent_dispatch serve",
    # An unrelated script, and a subcommand that is not the first positional.
    "python /x/other.py agent_dispatch serve",
    "python -m agent_dispatch --verbose serve",
    "python -m agent_dispatch.__main__ serve",
    "python -m",
])
def test_rejects_commands_that_only_mention_the_coordinator(cmdline: str) -> None:
    assert not is_coordinator_cmdline(cmdline)


@pytest.mark.parametrize("cmdline", [
    "python -magent_dispatch serve",
    "python -B -I -m agent_dispatch serve --passive",
    "python -W ignore -Xutf8 --check-hash-based-pycs never -m agent_dispatch serve",
    "/usr/bin/python3 /home/u/.local/bin/agent-dispatch serve --port 1",
])
def test_accepts_exact_coordinator_launches(cmdline: str) -> None:
    assert is_coordinator_cmdline(cmdline)


def _leased(*command: str, root: Path) -> list[str]:
    from agent_procutil._daemon_instance_child import leased_python_command

    return leased_python_command(list(command), bootstrap_root=root)[0]


def test_leased_bootstrap_text_is_pinned_to_procutil() -> None:
    from agent_procutil._daemon_instance_child import _BOOTSTRAP

    assert _LEASED_BOOTSTRAP == _BOOTSTRAP


def test_recognizes_the_coordinator_behind_a_leased_bootstrap(tmp_path: Path) -> None:
    root = tmp_path / "site-packages"
    (root / "agent_procutil").mkdir(parents=True)
    (root / "agent_procutil" / "_daemon_instance_child.py").write_text("")
    argv = _leased(
        sys.executable, "-X", f"{_MARKER}{tmp_path / 'apps'}",
        "-m", "agent_dispatch", "serve", "--port", "7", root=root,
    )
    assert "-c" in argv
    assert _kept(argv)
    assert coordinator_install_dir(_EXACT(argv)) == str(tmp_path / "apps")
    unrelated = _leased(sys.executable, "-m", "agent_dispatch", "supervise", "serve", root=root)
    assert not _kept(unrelated)
    other = _leased(sys.executable, "-m", "unrelated", "agent_dispatch", "serve", root=root)
    assert not _kept(other)


def _procutil_root(parent: Path, name: str) -> Path:
    root = parent / name
    (root / "agent_procutil").mkdir(parents=True)
    (root / "agent_procutil" / "_daemon_instance_child.py").write_text("")
    return root


def test_a_leased_root_containing_a_space_is_one_root(tmp_path: Path) -> None:
    root = _procutil_root(tmp_path, "site packages")
    argv = _leased(sys.executable, "-m", "agent_dispatch", "serve", "--port", "7", root=root)
    assert _kept(argv)
    assert str(root) in _split_cmdline(_EXACT(argv))


def test_a_leased_root_that_reads_like_a_launch_does_not_make_a_coordinator(
    tmp_path: Path,
) -> None:
    # The wrapped command is another module; only the root spells out a launch.
    root = _procutil_root(tmp_path, "site-packages agent-dispatch serve")
    argv = _leased(sys.executable, "-m", "unrelated", "serve", root=root)
    assert not _kept(argv)


def test_literal_quotes_inside_an_argument_are_kept(tmp_path: Path) -> None:
    # Only syntactic quoting is removed; a quote that is part of an argument
    # must not turn an unrelated script, home or bootstrap into a match.
    script = str(tmp_path / "agent-dispatch'")
    assert not _kept([sys.executable, script, "serve"])
    root = _procutil_root(tmp_path, "site-packages")
    assert not _kept(_leased(sys.executable, script, "serve", root=root))
    home = f"{tmp_path / 'home'}'"
    argv = [sys.executable, "-X", f"{_MARKER}{home}", "-m", "agent_dispatch", "serve"]
    assert coordinator_install_dir(_EXACT(argv)) == home
    quoted_boot = [
        sys.executable, "-c", f"'{_LEASED_BOOTSTRAP}'", str(root), "-m", "agent_dispatch", "serve",
    ]
    assert not _kept(quoted_boot)


@pytest.mark.skipif(os.name == "nt", reason="a backslash is a separator on Windows")
def test_a_posix_backslash_is_part_of_the_script_name(tmp_path: Path) -> None:
    # ``/h/other\agent-dispatch`` is one file named ``other\agent-dispatch``.
    script = str(tmp_path / "other\\agent-dispatch")
    argv = [sys.executable, "-X", f"{_MARKER}{tmp_path}", script, "serve"]
    assert not _kept(argv)
    root = _procutil_root(tmp_path, "site-packages")
    assert not _kept(_leased(sys.executable, script, "serve", root=root))
    assert not _kept([script, "serve"])
    procs, unclassified = _scan_ps(f"5 python {script} serve\n6 {script} serve\n")
    assert procs == [] and unclassified == []
    proc = tmp_path / "proc"
    (proc / "10").mkdir(parents=True)
    (proc / "10" / "cmdline").write_bytes(
        b"".join(os.fsencode(arg) + b"\0" for arg in argv)
    )
    census = _iter_proc(proc)
    assert census is not None and list(census) == []


def test_a_ps_listing_refuses_every_leased_launch_and_flags_its_pid() -> None:
    # ``ps`` cannot say where a leased root ends, and a root may itself spell out
    # a launch (``/tmp/site agent-dispatch serve `` next to ``/tmp/site``), so no
    # listing line carrying the bootstrap is read as a coordinator -- not even a
    # genuine one -- and its pid is reported as unclassified.
    leased = f"python -c {_LEASED_BOOTSTRAP}"
    procs, unclassified = _scan_ps(
        "\n".join([
            f"1 {leased} /tmp/site -m unrelated serve",
            f"2 {leased} /tmp/site agent-dispatch serve  -m unrelated serve",
            f"3 {leased} /tmp/site agent-dispatch serve ",
            f"4 {leased} /tmp/site -m agent_dispatch serve",
            "5 python -m agent_dispatch serve",
            "6 python -m unrelated serve",
        ])
    )
    assert [p.pid for p in procs] == [5]
    assert unclassified == [1, 2, 3, 4]


def test_a_windows_listing_flags_a_process_with_no_command_line() -> None:
    procs, unclassified = _scan_win("7\t\n8\tpython -m agent_dispatch serve\n9\tpython -m other\n")
    assert [p.pid for p in procs] == [8]
    assert unclassified == [7]


def test_the_public_listing_parsers_return_a_plain_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ps = parse_ps_output("5 python -m agent_dispatch serve\n")
    win = parse_win_output("8\tpython -m agent_dispatch serve\n")
    assert type(ps) is list and [p.pid for p in ps] == [5]
    assert type(win) is list and [p.pid for p in win] == [8]
    monkeypatch.setattr(
        reap_mod, "_iter_coordinator_processes_strict",
        lambda: _Census([CoordProc(pid=5, cmdline="x")], [6]),
    )
    census = reap_mod.iter_coordinator_processes()
    assert type(census) is list and [p.pid for p in census] == [5]


@pytest.mark.skipif(os.name == "nt", reason="procfs is POSIX-only")
def test_proc_census_preserves_argument_boundaries(tmp_path: Path) -> None:
    root = _procutil_root(tmp_path, "site packages")
    wrapped = _leased(sys.executable, "-m", "agent_dispatch", "serve", root=root)
    lookalike = _leased(
        sys.executable, "-m", "unrelated", "serve",
        root=_procutil_root(tmp_path, "site-packages agent-dispatch serve"),
    )
    proc = tmp_path / "proc"
    for pid, argv in {
        "10": wrapped,
        "11": lookalike,
        "12": [sys.executable, "-m", "agent_dispatch", "serve"],
        "13": [sys.executable, "-m", "agent_dispatch", "supervise", "serve"],
        "14": [],
    }.items():
        (proc / pid).mkdir(parents=True)
        (proc / pid / "cmdline").write_bytes(
            b"".join(os.fsencode(arg) + b"\0" for arg in argv)
        )
    (proc / "self").mkdir()
    (proc / "15").mkdir()  # exited between listing and reading

    procs = _iter_proc(proc)

    assert procs is not None
    assert sorted(p.pid for p in procs) == [10, 12]
    assert procs.unclassified == frozenset()
    assert _iter_proc(tmp_path / "missing") is None


@pytest.mark.skipif(os.name == "nt", reason="procfs is POSIX-only")
def test_proc_census_flags_an_entry_it_could_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = tmp_path / "proc"
    for pid in ("10", "11"):
        (proc / pid).mkdir(parents=True)
        (proc / pid / "cmdline").write_bytes(b"python\0-m\0agent_dispatch\0serve\0")
    real_read_bytes = Path.read_bytes

    def denied(self: Path) -> bytes:
        if self.parent.name == "10":
            raise PermissionError("hidepid")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", denied)
    census = _iter_proc(proc)

    assert census is not None
    assert [p.pid for p in census] == [11]
    assert census.unclassified == {10}


def test_only_the_exact_leased_bootstrap_is_accepted() -> None:
    boot = f'"{_LEASED_BOOTSTRAP}"'
    # Splitting is platform-specific (POSIX shlex treats backslashes as escapes).
    root = r"C:\py\Lib\site-packages" if os.name == "nt" else "/py/lib/site-packages"
    launch = "-m agent_dispatch serve"
    assert is_coordinator_cmdline(f"python.exe -c {boot} {root} {launch}")
    for cmdline in (
        f'python.exe -c "{_LEASED_BOOTSTRAP}; pass" {root} {launch}',
        f"python.exe -c {boot} relative/root {launch}",
        f"python.exe -c {boot}",
        f"python.exe -cX {boot} {root} {launch}",
        f"python.exe -c {boot} {root} -c {boot} {root} {launch}",
        f"python.exe -c {boot} {root} -c pass agent_dispatch serve",
        f"python.exe -c {boot} {root} -m agent_dispatch supervise serve",
    ):
        assert not is_coordinator_cmdline(cmdline), cmdline


def test_install_marker_is_read_only_from_interpreter_options() -> None:
    assert coordinator_install_dir(
        "python -X agent_dispatch_install_dir=/h/a -m agent_dispatch serve"
    ) == "/h/a"
    assert coordinator_install_dir(
        "python -Xagent_dispatch_install_dir=/h/a -m agent_dispatch serve"
    ) == "/h/a"
    assert coordinator_install_dir(
        "python -m agent_dispatch serve -X agent_dispatch_install_dir=/h/a"
    ) is None
    assert coordinator_install_dir(
        "python -X agent_dispatch_install_dir=/h/a -m unrelated agent_dispatch serve"
    ) is None


def _marked(python: Path, home: Path, pid: int) -> CoordProc:
    return CoordProc(
        pid, f'"{python}" -X "{_MARKER}{home}" -m agent_dispatch serve --port {pid}',
    )


def test_reap_never_selects_another_install_homes_coordinators(tmp_path: Path) -> None:
    home_a, home_b = tmp_path / "a" / "agent-dispatch", tmp_path / "b" / "agent-dispatch"
    python = tmp_path / "py" / "python.exe"
    procs = [
        _marked(python, home_a, 10),  # home A active
        _marked(python, home_a, 11),  # home A straggler
        _marked(python, home_b, 20),  # home B active
        _marked(python, home_b, 21),  # home B straggler: B's own cutover owns it
        CoordProc(30, f'"{home_b / "bin" / "python"}" -m agent_dispatch serve'),
        CoordProc(40, f'"{python}" -X "{_MARKER}relative" -m agent_dispatch serve'),
    ]
    killed: list[int] = []

    def terminate(pid: int) -> bool:
        killed.append(pid)
        return True

    result = reap_superseded_coordinators(
        keep_pids={10}, list_procs=lambda: procs, terminate=terminate, home=home_a,
    )

    assert killed == [11]
    assert result.reaped == [11]


def test_reap_defaults_to_this_process_install_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home_a, home_b = tmp_path / "a", tmp_path / "b"
    python = tmp_path / "python.exe"
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(home_a))
    procs = [_marked(python, home_a, 10), _marked(python, home_a, 11),
             _marked(python, home_b, 20)]
    killed: list[int] = []

    def terminate(pid: int) -> bool:
        killed.append(pid)
        return True

    reap_superseded_coordinators(keep_pids={10}, list_procs=lambda: procs, terminate=terminate)

    assert killed == [11]


def test_scoped_home_never_reaps_an_unmarked_coordinator_from_another_home(
    tmp_path: Path,
) -> None:
    legacy = tmp_path / "user" / ".agent-dispatch"
    legacy_python = legacy / "versions" / "1" / "python"
    procs = [
        CoordProc(10, f'"{legacy_python}" -m agent_dispatch serve'),
        CoordProc(11, f'"{legacy_python}" -m agent_dispatch serve --passive'),
    ]
    killed: list[int] = []

    def terminate(pid: int) -> bool:
        killed.append(pid)
        return True

    reap_superseded_coordinators(
        keep_pids={99}, list_procs=lambda: procs, terminate=terminate,
        home=tmp_path / "manager" / "agent-dispatch",
    )
    assert killed == []

    reap_superseded_coordinators(
        keep_pids={10}, list_procs=lambda: procs, terminate=terminate, home=legacy,
    )
    assert killed == [11]


def _record_signals(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Record real signals; the liveness probe (signal 0) sees a dead pid once signalled."""
    sent: list[int] = []

    def kill(pid: int, sig: int) -> None:
        if sig == 0:
            if sent:
                raise ProcessLookupError()
            return
        sent.append(sig)

    monkeypatch.setattr("os.kill", kill)
    return sent


def _empty_census() -> list[CoordProc]:
    return []


def test_empty_procfs_cannot_prove_absence(tmp_path: Path) -> None:
    assert _iter_proc(tmp_path) is None


@pytest.mark.parametrize("failure", [OSError(), subprocess.TimeoutExpired("enumerator", 1)])
def test_unavailable_native_enumerator_leaves_identity_unknown(
    monkeypatch: pytest.MonkeyPatch, failure: Exception,
) -> None:
    monkeypatch.setattr(reap_mod, "_iter_proc", lambda: None)
    monkeypatch.setattr(reap_mod, "powershell_host", lambda: "powershell.exe")
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=failure))
    assert _confirmed_gone_or_reused(123) is None


@pytest.mark.parametrize("windows", [False, True], ids=["ps", "cim"])
@pytest.mark.parametrize(("code", "output"), [
    (1, ""), (1, "12\tunrelated\n"), (0, " \r\n"), (0, "no usable rows\n"),
])
def test_failed_process_listing_cannot_confirm_absence_or_authorize_a_signal(
    monkeypatch: pytest.MonkeyPatch, windows: bool, code: int, output: str,
) -> None:
    monkeypatch.setattr(reap_mod, "_iter_proc", lambda: None)
    monkeypatch.setattr(reap_mod, "powershell_host", lambda: "powershell.exe")
    monkeypatch.setattr(subprocess, "run", Mock(return_value=subprocess.CompletedProcess(
        ["enumerator"], code, stdout=output, stderr="private diagnostic",
    )))
    enumerate_procs = reap_mod._iter_windows if windows else reap_mod._iter_posix
    sent = _record_signals(monkeypatch)
    with pytest.raises(RuntimeError, match="process census") as failure:
        enumerate_procs()
    assert "private diagnostic" not in str(failure.value)
    assert not reap_mod.terminate_pid(
        123, is_windows=windows,
        confirmed_gone_or_reused=lambda pid: _confirmed_gone_or_reused(pid, list_procs=enumerate_procs),
    )
    assert sent == []
    assert reap_mod.iter_coordinator_processes() == []


@pytest.mark.parametrize("windows", [False, True], ids=["ps", "cim"])
def test_successful_listing_with_no_coordinators_can_confirm_absence(
    monkeypatch: pytest.MonkeyPatch, windows: bool,
) -> None:
    monkeypatch.setattr(reap_mod, "_iter_proc", lambda: None)
    monkeypatch.setattr(reap_mod, "powershell_host", lambda: "powershell.exe")
    monkeypatch.setattr(subprocess, "run", Mock(return_value=subprocess.CompletedProcess(
        ["enumerator"], 0, stdout="12\tunrelated\n",
    )))
    enumerate_procs = reap_mod._iter_windows if windows else reap_mod._iter_posix
    assert _confirmed_gone_or_reused(123, list_procs=enumerate_procs) is True


_REUSED_BY_A_LEASED_LAUNCH = f"123 python -c {_LEASED_BOOTSTRAP} /tmp/site -m unrelated serve\n"


def _ps_census(*listings: str) -> Callable[[], list[CoordProc]]:
    remaining = iter(listings)
    return lambda: _Census(*_scan_ps(next(remaining)))


def test_a_coordinator_pid_reused_by_a_leased_launch_is_never_signalled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``ps`` fallback: the selected coordinator exited and its number now
    belongs to an unrelated leased launch the listing cannot parse. Its identity
    is unknown, so it is neither signalled nor reported gone."""
    sent = _record_signals(monkeypatch)

    ok = reap_mod.terminate_pid(
        123,
        grace_seconds=1.0,
        poll_seconds=0.0,
        sleep=lambda _s: None,
        confirmed_gone_or_reused=lambda pid: _confirmed_gone_or_reused(
            pid, list_procs=_ps_census(_REUSED_BY_A_LEASED_LAUNCH),
        ),
        is_windows=False,
    )
    assert ok is False
    assert sent == []


def test_a_coordinator_pid_reused_while_awaiting_sigterm_is_not_escalated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _record_signals(monkeypatch)
    census = _ps_census("123 python -m agent_dispatch serve\n", _REUSED_BY_A_LEASED_LAUNCH)

    ok = reap_mod.terminate_pid(
        123,
        grace_seconds=0.0,
        poll_seconds=0.0,
        sleep=lambda _s: None,
        pid_alive=lambda _pid: True,
        confirmed_gone_or_reused=lambda pid: _confirmed_gone_or_reused(
            pid, list_procs=census,
        ),
        is_windows=False,
    )
    assert ok is False
    assert sent == [signal.SIGTERM]


@pytest.mark.skipif(os.name == "nt", reason="procfs is POSIX-only")
def test_a_transiently_unreadable_pid_is_left_unverified_without_a_second_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient read error skips a live coordinator; the census verdict is
    "unknown", so it is not signalled and not reported gone, and nothing reads it
    again to turn that skip into a confirmed absence."""
    proc = tmp_path / "proc"
    (proc / "123").mkdir(parents=True)
    (proc / "123" / "cmdline").write_bytes(b"python\0-m\0agent_dispatch\0serve\0")
    real_read_bytes = Path.read_bytes
    reads: list[Path] = []

    def flaky(self: Path) -> bytes:
        if proc not in self.parents:
            return real_read_bytes(self)
        reads.append(self)
        if len(reads) == 1:
            raise OSError("transient I/O error")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", flaky)
    sent = _record_signals(monkeypatch)

    def census() -> list[CoordProc]:
        found = _iter_proc(proc)
        assert found is not None
        return found

    ok = reap_mod.terminate_pid(
        123,
        grace_seconds=1.0,
        poll_seconds=0.0,
        sleep=lambda _s: None,
        confirmed_gone_or_reused=lambda pid: _confirmed_gone_or_reused(
            pid, list_procs=census,
        ),
        is_windows=False,
    )
    assert ok is False
    assert sent == []
    assert len(reads) == 1  # the verdict came from the census alone


def test_a_pid_the_census_confirms_gone_is_never_signalled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _record_signals(monkeypatch)

    ok = reap_mod.terminate_pid(
        123,
        confirmed_gone_or_reused=lambda pid: _confirmed_gone_or_reused(
            pid, list_procs=_empty_census,
        ),
        is_windows=False,
    )
    assert ok is True
    assert sent == []


def test_the_home_scoped_reap_never_signals_a_selected_pid_the_census_could_not_classify(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    home = tmp_path / "agent-dispatch"
    cmdline = f'"{tmp_path / "py"}" -X "{_MARKER}{home}" -m agent_dispatch serve'
    sent = _record_signals(monkeypatch)
    monkeypatch.setattr(
        reap_mod, "_iter_coordinator_processes_strict", lambda: _Census(unclassified=[2]),
    )

    result = reap_superseded_coordinators(
        keep_pids={1},
        list_procs=lambda: [CoordProc(1, cmdline), CoordProc(2, cmdline)],
        home=home,
    )
    assert sent == []
    assert result.reaped == []
    assert result.errors == ["terminate pid=2 failed"]
