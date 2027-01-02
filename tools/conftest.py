"""Repository tool test portfolio markers."""

from collections.abc import Callable
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from plugin_test_command_safety import install_command_guard
from pytest_portfolio_guard import configure_temp_links

install_command_guard()


@pytest.fixture(scope="session")
def application_python(tmp_path_factory: pytest.TempPathFactory) -> Path:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("a real uv executable is required")
    root = tmp_path_factory.mktemp("application-managed-python")
    home = root / "home"
    home.mkdir()
    environment = {
        key: value for key, value in os.environ.items()
        if not key.startswith("UV_") and key not in {"VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME"}
    }
    environment.update(
        HOME=str(home), USERPROFILE=str(home),
        UV_PYTHON_INSTALL_DIR=str(root / "python"), UV_CACHE_DIR=str(root / "cache"),
    )
    if os.name == "nt":
        environment.update(HOMEDRIVE=home.drive, HOMEPATH=str(home)[len(home.drive):])
    version = ".".join(map(str, sys.version_info[:3]))
    result = subprocess.run(
        [uv, "python", "install", "--no-bin", "--no-registry", version],
        env=environment, capture_output=True, text=True, timeout=30,
        creationflags=vars(subprocess)["CREATE_NO_WINDOW"] if os.name == "nt" else 0,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return root / "python"


@pytest.fixture
def native_file_symlink() -> Callable[..., None]:
    def create(path: Path, target: Path | str, *, target_is_directory: bool = False) -> None:
        try:
            path.symlink_to(target, target_is_directory=target_is_directory)
        except OSError as error:
            if os.name == "nt" and getattr(error, "winerror", None) == 1314:
                pytest.skip("native symlink creation requires Windows privilege")
            raise

    return create


def pytest_configure(config: pytest.Config) -> None:
    configure_temp_links(config)
    config.addinivalue_line(
        "markers",
        "runner_exhaustive: expanded environment-runner process scenarios (manual CI)",
    )
