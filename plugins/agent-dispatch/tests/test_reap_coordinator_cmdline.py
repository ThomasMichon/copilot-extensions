"""Coordinator command-line matching and install-home scoped reaping."""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
from pathlib import Path

import pytest

import agent_dispatch.reap as reap_mod
from agent_dispatch.reap import (
    CoordProc,
    _cmdline_unreadable,
    _confirmed_gone_or_reused,
    _iter_proc,
    _split_cmdline,
    coordinator_install_dir,
    is_coordinator_cmdline,
    parse_ps_output,
    reap_superseded_coordinators,
)

_MARKER = "agent_dispatch_install_dir="

# An argument vector rendered so it splits back exactly: the Windows command
# line, or what /proc/<pid>/cmdline is turned into on POSIX.
_EXACT = subprocess.list2cmdline if os.name == "nt" else shlex.join
_FORMS = ["exact", "listing"]


def _kept(argv: list[str], form: str) -> str | None:
    """The command line the census keeps for ``argv``, else ``None``.

    ``exact`` is a faithfully quoted vector; ``listing`` is what ``ps`` prints,
    the arguments joined by single spaces with no quoting.
    """
    if form == "exact":
        cmdline = _EXACT(argv)
        return cmdline if is_coordinator_cmdline(cmdline) else None
    procs = parse_ps_output(f"1 {' '.join(argv)}")
    return procs[0].cmdline if procs else None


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

    from agent_dispatch.reap import _LEASED_BOOTSTRAP

    assert _LEASED_BOOTSTRAP == _BOOTSTRAP


@pytest.mark.parametrize("form", _FORMS)
def test_recognizes_the_coordinator_behind_a_leased_bootstrap(
    tmp_path: Path, form: str,
) -> None:
    root = tmp_path / "site-packages"
    (root / "agent_procutil").mkdir(parents=True)
    (root / "agent_procutil" / "_daemon_instance_child.py").write_text("")
    argv = _leased(
        sys.executable, "-X", f"{_MARKER}{tmp_path / 'apps'}",
        "-m", "agent_dispatch", "serve", "--port", "7", root=root,
    )
    assert "-c" in argv
    cmdline = _kept(argv, form)
    assert cmdline is not None
    assert coordinator_install_dir(cmdline) == str(tmp_path / "apps")
    unrelated = _leased(sys.executable, "-m", "agent_dispatch", "supervise", "serve", root=root)
    assert _kept(unrelated, form) is None
    other = _leased(sys.executable, "-m", "unrelated", "agent_dispatch", "serve", root=root)
    assert _kept(other, form) is None


def _procutil_root(parent: Path, name: str) -> Path:
    root = parent / name
    (root / "agent_procutil").mkdir(parents=True)
    (root / "agent_procutil" / "_daemon_instance_child.py").write_text("")
    return root


@pytest.mark.parametrize("form", _FORMS)
def test_a_leased_root_containing_a_space_is_one_root(tmp_path: Path, form: str) -> None:
    root = _procutil_root(tmp_path, "site packages")
    argv = _leased(sys.executable, "-m", "agent_dispatch", "serve", "--port", "7", root=root)
    assert _kept(argv, form) is not None


@pytest.mark.parametrize("form", _FORMS)
def test_a_leased_root_that_reads_like_a_launch_does_not_make_a_coordinator(
    tmp_path: Path, form: str,
) -> None:
    # The wrapped command is another module; only the root spells out a launch.
    root = _procutil_root(tmp_path, "site-packages agent-dispatch serve")
    argv = _leased(sys.executable, "-m", "unrelated", "serve", root=root)
    assert _kept(argv, form) is None


def test_an_ambiguous_listing_of_a_leased_root_is_refused(tmp_path: Path) -> None:
    _procutil_root(tmp_path, "site")
    root = _procutil_root(tmp_path, "site packages")
    argv = _leased(sys.executable, "-m", "agent_dispatch", "serve", root=root)
    # ``<tmp>/site packages -m agent_dispatch serve`` could be either root, and a
    # listing cannot say which; the exact vector still can.
    assert _kept(argv, "listing") is None
    assert _kept(argv, "exact") is not None


def test_a_listing_keeps_a_leased_root_whitespace_literally(tmp_path: Path) -> None:
    # Roots ``site`` and ``site  agent-dispatch serve`` (two spaces) both exist, so
    # collapsing whitespace would read an unrelated wrapped launch as a coordinator.
    _procutil_root(tmp_path, "site")
    spaced = _procutil_root(tmp_path, "site  agent-dispatch serve")
    unrelated = _leased(sys.executable, "-m", "unrelated", "serve", root=spaced)
    assert _kept(unrelated, "listing") is None
    assert _kept(unrelated, "exact") is None
    # Alone, the double-space root is one root and the real coordinator is kept.
    only = _procutil_root(tmp_path / "only", "site  packages")
    argv = _leased(sys.executable, "-m", "agent_dispatch", "serve", root=only)
    cmdline = _kept(argv, "listing")
    assert cmdline is not None
    assert str(only) in _split_cmdline(cmdline)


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
    assert _iter_proc(tmp_path / "missing") is None


def test_only_the_exact_leased_bootstrap_is_accepted() -> None:
    from agent_dispatch.reap import _LEASED_BOOTSTRAP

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


def test_cmdline_unreadable_flags_only_a_live_entry_that_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = tmp_path / "proc"
    (proc / "10").mkdir(parents=True)
    (proc / "10" / "cmdline").write_bytes(b"python\0")
    assert _cmdline_unreadable(10, proc) is False  # readable
    assert _cmdline_unreadable(11, proc) is False  # no entry: gone
    assert _cmdline_unreadable(10, tmp_path / "missing") is False  # no procfs

    real_read_bytes = Path.read_bytes

    def denied(self: Path) -> bytes:
        if self.parent.name == "10":
            raise PermissionError("hidepid")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", denied)
    assert _cmdline_unreadable(10, proc) is True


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


def test_a_coordinator_whose_cmdline_became_unreadable_is_still_signalled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The strict census omits a process whose cmdline it cannot read; that
    omission is not proof the pid is gone, so termination must still signal it."""
    sent = _record_signals(monkeypatch)
    monkeypatch.setattr(reap_mod, "_cmdline_unreadable", lambda pid: True)

    ok = reap_mod.terminate_pid(
        123,
        grace_seconds=1.0,
        poll_seconds=0.0,
        sleep=lambda _s: None,
        confirmed_gone_or_reused=lambda pid: _confirmed_gone_or_reused(
            pid, list_procs=_empty_census,
        ),
        is_windows=False,
    )
    assert ok is True
    assert sent == [signal.SIGTERM]


def test_a_pid_the_census_confirms_gone_is_never_signalled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _record_signals(monkeypatch)
    monkeypatch.setattr(reap_mod, "_cmdline_unreadable", lambda pid: False)

    ok = reap_mod.terminate_pid(
        123,
        confirmed_gone_or_reused=lambda pid: _confirmed_gone_or_reused(
            pid, list_procs=_empty_census,
        ),
        is_windows=False,
    )
    assert ok is True
    assert sent == []


def test_the_home_scoped_reap_signals_a_selected_coordinator_that_turned_unreadable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    home = tmp_path / "agent-dispatch"
    cmdline = f'"{tmp_path / "py"}" -X "{_MARKER}{home}" -m agent_dispatch serve'
    sent = _record_signals(monkeypatch)
    monkeypatch.setattr(reap_mod, "_iter_coordinator_processes_strict", _empty_census)
    monkeypatch.setattr(reap_mod, "_cmdline_unreadable", lambda pid: True)

    result = reap_superseded_coordinators(
        keep_pids={1},
        list_procs=lambda: [CoordProc(1, cmdline), CoordProc(2, cmdline)],
        home=home,
    )
    assert sent == [signal.SIGTERM]
    assert result.reaped == [2]
