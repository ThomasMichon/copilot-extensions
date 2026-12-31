"""Windows child environments keep standard variable-name casing."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from agent_remote_driver.windows_env import windows_spawn_env

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows environment names")


def test_other_platforms_pass_through(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    env = {"SYSTEMROOT": "c"}
    result = windows_spawn_env(env)
    assert result == env and result is not env


@windows_only
def test_upper_case_names_take_standard_spelling() -> None:
    env = {"SYSTEMROOT": "c", "PROGRAMDATA": "p", "SAMPLE_CUSTOM": "d"}
    assert windows_spawn_env(env) == {"SystemRoot": "c", "ProgramData": "p", "SAMPLE_CUSTOM": "d"}


@windows_only
def test_names_dedupe_case_insensitively_and_explicit_casing_is_kept() -> None:
    env = {"SYSTEMROOT": "old", "MyVar": "x", "systemRoot": "new"}
    assert windows_spawn_env(env) == {"systemRoot": "new", "MyVar": "x"}


@windows_only
def test_real_child_sees_standard_system_root_casing() -> None:
    upper = {key.upper(): value for key, value in os.environ.items()}

    def system_root_names(env: dict[str, str]) -> list[str]:
        output = subprocess.run(
            ["cmd.exe", "/d", "/c", "set", "SystemRoot"],
            env=env, capture_output=True, text=True, check=True, timeout=30,
        ).stdout
        return [line.partition("=")[0] for line in output.splitlines() if "=" in line]

    assert system_root_names(upper) == ["SYSTEMROOT"]  # The defect being fixed.
    assert system_root_names(windows_spawn_env(upper)) == ["SystemRoot"]
