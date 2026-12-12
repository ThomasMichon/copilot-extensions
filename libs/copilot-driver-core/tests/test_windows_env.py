"""Windows child environments keep native variable-name casing."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from agent_remote_driver import windows_env
from agent_remote_driver.windows_env import windows_spawn_env


def _windows(monkeypatch: pytest.MonkeyPatch, native: dict[str, str]) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(windows_env, "_native_key_map", lambda: native)


def test_upper_case_names_take_native_then_standard_spelling(monkeypatch: pytest.MonkeyPatch) -> None:
    _windows(monkeypatch, {"WINDIR": "windir", "PATH": "PATH"})
    env = {"WINDIR": "a", "PATH": "b", "SYSTEMROOT": "c", "CUSTOM": "d"}
    assert windows_spawn_env(env) == {"windir": "a", "Path": "b", "SystemRoot": "c", "CUSTOM": "d"}


def test_names_dedupe_case_insensitively_and_explicit_casing_is_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _windows(monkeypatch, {})
    env = {"SYSTEMROOT": "old", "MyVar": "x", "systemRoot": "new"}
    assert windows_spawn_env(env) == {"systemRoot": "new", "MyVar": "x"}


def test_other_platforms_pass_through(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    env = {"SYSTEMROOT": "c"}
    result = windows_spawn_env(env)
    assert result == env and result is not env


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process environment block")
def test_real_child_sees_standard_system_root_casing() -> None:
    assert "SYSTEMROOT" in windows_env._native_key_map()
    upper = {key.upper(): value for key, value in os.environ.items()}

    def system_root_names(env: dict[str, str]) -> list[str]:
        output = subprocess.run(
            ["cmd.exe", "/d", "/c", "set", "SystemRoot"],
            env=env, capture_output=True, text=True, check=True, timeout=30,
        ).stdout
        return [line.partition("=")[0] for line in output.splitlines() if "=" in line]

    assert system_root_names(upper) == ["SYSTEMROOT"]  # The defect being fixed.
    assert system_root_names(windows_spawn_env(upper)) == ["SystemRoot"]
