"""Far-side Session Host paths are derived and checked before anything is sent.

Launch, the ready poll, recovery and the stop all name the same far-side
paths. Every one is built by one normalizer and checked by the validator the
readers and the stop apply, so a launch never starts a Host at a path they
would later refuse (and so could never stop).
"""

from __future__ import annotations

from typing import Any, cast

import pytest
from test_codespace_spawner import _FakeTransport, _patch_common

from agent_remote_driver.session_host import protocol as proto
from agent_bridge.session_host import spawner as sp
from agent_bridge.session_host.ssh_destination import remote_child_path

_READY = {"pid": 111, "child_pid": 222, "port": 51000, "protocol_version": proto.PROTOCOL_VERSION}


class _Home(_FakeTransport):
    def __init__(self, home: object) -> None:
        super().__init__(dict(_READY))
        self.home = home

    async def home_dir(self) -> Any:
        return self.home


@pytest.mark.asyncio
async def test_a_home_with_a_trailing_slash_names_one_authority_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_common(monkeypatch)
    transport = _Home("/home/vscode/")

    spawner = sp.CodeSpaceSpawner(cast(sp.RemoteTransport, transport), ready_timeout=5)

    spawned = await spawner.spawn(["copilot", "--acp", "--stdio"], session_id="sess1")

    expected = "/home/vscode/.agent-bridge/session-hosts/host-sess1.json"
    assert spawned.state_file == expected
    launch = next(command for command in transport.runs if "setsid nohup" in command)
    assert expected in launch
    assert not any("/home/vscode//" in command for command in transport.runs)


@pytest.mark.asyncio
@pytest.mark.parametrize("home", ["/", "//", "", "relative/home", "/home/u/../v", None])
async def test_an_unusable_home_is_refused_before_anything_is_sent(
    monkeypatch: pytest.MonkeyPatch, home: object,
) -> None:
    _patch_common(monkeypatch)
    transport = _Home(home)

    spawner = sp.CodeSpaceSpawner(cast(sp.RemoteTransport, transport), ready_timeout=5)

    with pytest.raises(ValueError, match="far-side Session Host"):
        await spawner.spawn(["copilot", "--acp", "--stdio"], session_id="sess1")

    assert transport.runs == []
    assert transport.pushed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("remote_dir", ["/", "relative/dir", "/srv/a/../b"])
async def test_an_unusable_remote_dir_is_refused_before_anything_is_sent(
    monkeypatch: pytest.MonkeyPatch, remote_dir: str,
) -> None:
    _patch_common(monkeypatch)
    transport = _Home("/home/vscode")

    with pytest.raises(ValueError, match="far-side Session Host"):
        await sp.CodeSpaceSpawner(
            cast(sp.RemoteTransport, transport), remote_dir=remote_dir, ready_timeout=5,
        ).spawn(
            ["copilot", "--acp", "--stdio"], session_id="sess1",
        )

    assert transport.runs == []
    assert transport.pushed == []


@pytest.mark.parametrize(("base", "expected"), [
    ("/home/u", "/home/u/x/host.json"),
    ("/home/u/", "/home/u/x/host.json"),
    ("/home/u///", "/home/u/x/host.json"),
])
def test_the_one_path_builder_drops_trailing_slashes(base: str, expected: str) -> None:
    assert remote_child_path(base, "x/host.json") == expected


@pytest.mark.parametrize("index", [0, 1, 2])
@pytest.mark.parametrize("bad", ["/home/u//x", "relative/x", "/home/u/./x", "/"])
def test_the_launch_command_refuses_an_unchecked_path(index: int, bad: str) -> None:
    paths = ["/srv/a/session-host-abc.pyz", "/srv/a/host-s1.json", "/srv/a/host-s1.log"]
    paths[index] = bad

    with pytest.raises(ValueError, match="far-side Session Host"):
        sp.build_remote_launch(
            paths[0], paths[1], paths[2], ["copilot", "--acp", "--stdio"], nonce="n",
        )
