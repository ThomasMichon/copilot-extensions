"""Guard the vendored-lib ``[tool.uv] cache-keys`` contract.

Plugin installers install each plugin in one ``uv pip install`` transaction
and rely on every vendored lib's ``cache-keys`` (instead of per-package
``--refresh-package`` / ``--reinstall-package`` flags) to rebuild a lib whose
source changed without a version bump.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib  # type: ignore[no-redef,import-not-found,unused-ignore]

REPO = Path(__file__).resolve().parents[1]


def _lib_pyprojects() -> list[Path]:
    paths = sorted(REPO.glob("libs/*/pyproject.toml")) + sorted(REPO.glob("plugins/*/libs/*/pyproject.toml"))
    return [path for path in paths if not path.is_symlink()]


def _glob_regex(pattern: str) -> re.Pattern[str]:
    parts = re.split(r"(\*\*/|\*)", pattern)
    body = "".join({"**/": "(?:.*/)?", "*": "[^/]*"}.get(part, re.escape(part)) for part in parts)
    return re.compile(body + r"\Z")


def _tracked_sources(lib_dir: Path) -> list[str]:
    try:
        listed = subprocess.run(
            ["git", "ls-files", "--", "."], cwd=lib_dir, capture_output=True, text=True, check=True
        ).stdout.split()
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("git checkout required to enumerate tracked lib sources")
    if (lib_dir / "src").is_dir():
        return [path for path in listed if path.startswith("src/") and ".egg-info/" not in path]
    return [path for path in listed if "/" not in path and path.endswith(".py")]


@pytest.mark.parametrize("pyproject", _lib_pyprojects(), ids=lambda p: p.parent.relative_to(REPO).as_posix())
def test_vendored_lib_declares_source_cache_keys(pyproject: Path) -> None:
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    keys = [entry["file"] for entry in data["tool"]["uv"]["cache-keys"]]
    assert "pyproject.toml" in keys
    # src/**/* would also hash src/*.egg-info/ and __pycache__/ residue.
    assert not any(key.startswith("src/**") or key.endswith("/*") for key in keys), keys
    patterns = [_glob_regex(key) for key in keys]
    tracked = _tracked_sources(pyproject.parent)
    assert tracked
    uncovered = [path for path in tracked if not any(p.match(path) for p in patterns)]
    assert not uncovered, f"{pyproject}: cache-keys miss tracked sources {uncovered}"


def _write_lib(root: Path, name: str, value: str, *, cache_keys: bool) -> None:
    package = root / name / "src" / name
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(f'VALUE = "{value}"\n', encoding="utf-8")
    pyproject = (
        '[build-system]\nrequires = ["setuptools>=61"]\nbuild-backend = "setuptools.build_meta"\n\n'
        f'[project]\nname = "{name}"\nversion = "0.1.0"\n'
    )
    if cache_keys:
        pyproject += (
            f'\n[tool.uv]\ncache-keys = [{{ file = "pyproject.toml" }}, {{ file = "src/{name}/**/*.py" }}]\n'
        )
    (root / name / "pyproject.toml").write_text(pyproject, encoding="utf-8")


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is required")
def test_edit_without_version_bump_rebuilds_only_cache_keyed_lib(tmp_path: Path) -> None:
    uv = shutil.which("uv")
    assert uv is not None
    env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
    env.update({"UV_CACHE_DIR": str(tmp_path / "cache"), "NO_COLOR": "1"})
    _write_lib(tmp_path, "cklib", "v1", cache_keys=True)
    _write_lib(tmp_path, "plainlib", "v1", cache_keys=False)
    root = tmp_path / "ckroot"
    root.mkdir()
    (root / "ckroot.py").write_text("", encoding="utf-8")
    (root / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools>=61"]\nbuild-backend = "setuptools.build_meta"\n\n'
        '[project]\nname = "ckroot"\nversion = "0.1.0"\ndependencies = ["cklib", "plainlib"]\n\n'
        '[tool.setuptools]\npy-modules = ["ckroot"]\n\n'
        '[tool.uv.sources]\ncklib = { path = "../cklib" }\nplainlib = { path = "../plainlib" }\n',
        encoding="utf-8",
    )

    def install(venv: str) -> tuple[str, str]:
        python = tmp_path / venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if not python.exists():
            subprocess.run([uv, "venv", "--python", sys.executable, str(tmp_path / venv)], env=env, check=True)
        result = subprocess.run(
            [uv, "pip", "install", "--python", str(python), str(root)],
            env=env, capture_output=True, text=True, check=True,
        )
        values = subprocess.run(
            [str(python), "-c", "import cklib, plainlib; print(cklib.VALUE, plainlib.VALUE)"],
            capture_output=True, text=True, check=True,
        ).stdout.split()
        return result.stderr, " ".join(values)

    output, values = install("a")
    assert "Built cklib" in output and values == "v1 v1"

    output, values = install("b")
    assert "Built cklib" not in output, output
    assert values == "v1 v1"

    for name in ("cklib", "plainlib"):
        (tmp_path / name / "src" / name / "__init__.py").write_text('VALUE = "v2"\n', encoding="utf-8")

    output, values = install("c")
    assert "Built cklib" in output, output
    assert values == "v2 v1"  # the control lib without cache-keys serves its stale wheel

    _, values = install("a")
    assert values.split()[0] == "v2"
