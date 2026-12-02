"""Coordinator command-line matching with interpreter options."""

from __future__ import annotations

from agent_dispatch.reap import is_coordinator_cmdline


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
