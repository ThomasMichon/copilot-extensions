"""Installation-local Windows scheduling intent, never repository preferences."""

from pathlib import Path

import yaml


def _read_install_config_policy(home: Path, key: str) -> str:
    path = home / "config.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("installation config.yaml must be a mapping")
    policy = data.get(key, "preserve")
    if not isinstance(policy, str) or policy not in ("preserve", "enabled", "absent"):
        raise ValueError(f"{key} must be preserve, enabled, or absent")
    return policy


def windows_scheduled_task(home: Path) -> str:
    return _read_install_config_policy(home, "windows_scheduled_task")


def analytics_scheduled_task(home: Path) -> str:
    return _read_install_config_policy(home, "analytics_scheduled_task")
