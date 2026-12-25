"""Guard the vendored-lib ``[tool.uv] cache-keys`` contract.

Plugin installers install each plugin in one ``uv pip install`` transaction
and rely on every vendored lib's ``cache-keys`` (instead of per-package
``--refresh-package`` / ``--reinstall-package`` flags) to rebuild a lib whose
source changed without a version bump.
"""

from __future__ import annotations

import json
import os
import re
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

REPO = Path(__file__).resolve().parents[1]


def _lib_pyprojects() -> list[Path]:
    paths = sorted(REPO.glob("libs/*/pyproject.toml")) + sorted(REPO.glob("plugins/*/libs/*/pyproject.toml"))
    return [path for path in paths if not path.is_symlink()]


def _glob_regex(pattern: str) -> re.Pattern[str]:
    parts = re.split(r"(\*\*/|\*)", pattern)
    body = "".join({"**/": "(?:.*/)?", "*": "[^/]*"}.get(part, re.escape(part)) for part in parts)
    return re.compile(body + r"\Z")


def _tracked(directory: Path) -> list[str]:
    try:
        return subprocess.run(
            ["git", "ls-files", "--", "."], cwd=directory, capture_output=True, text=True, check=True
        ).stdout.split()
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("git checkout required to enumerate tracked sources")


def _tracked_sources(lib_dir: Path) -> list[str]:
    listed = _tracked(lib_dir)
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
    if (pyproject.parent / "setup.py").is_file():
        tracked.append("setup.py")
    assert tracked
    uncovered = [path for path in tracked if not any(p.match(path) for p in patterns)]
    assert not uncovered, f"{pyproject}: cache-keys miss tracked sources {uncovered}"


# Suffixes standalone_build.application_resources embeds from its patterns.
_EMBEDDED_SUFFIXES = {".py", ".ps1", ".sh", ".cmd", ".conf", ".pyz", ".json", ".yaml", ".awk", ".cs", ".mjs"}


def _packaged_destinations(plugin: Path) -> list[str]:
    """Paths materialized into the plugin by packaged-assets.json and launch-wrapper-assets.json."""
    destinations: list[str] = []
    packaged, wrappers = plugin / "packaged-assets.json", plugin / "launch-wrapper-assets.json"
    if packaged.is_file():
        groups = json.loads(packaged.read_text(encoding="utf-8"))["groups"]
        destinations += [f"{group['payloadDir']}/{name}" for group in groups for name in group["files"]]
    if wrappers.is_file():
        document = json.loads(wrappers.read_text(encoding="utf-8"))
        if "payloadDir" in document:
            destinations += [f"{document['payloadDir']}/{name}" for name in document["files"]]
    return destinations


def _package_data(data: dict[str, Any]) -> list[str]:
    """Declared [tool.setuptools.package-data] patterns as src/-relative paths."""
    declared = data["tool"].get("setuptools", {}).get("package-data", {})
    return [
        f"src/{package.replace('.', '/')}/{pattern}" for package, patterns in declared.items() for pattern in patterns
    ]


def _setup_inputs(plugin: Path, candidates: list[str]) -> list[str]:
    """Wheel inputs outside src/: setup.py, its helper and companions, embedded application resources."""
    setup = plugin / "setup.py"
    if not setup.is_file():
        return []
    text = setup.read_text(encoding="utf-8")
    build = runpy.run_path(str(REPO / "libs/versioned-runtime/standalone_build.py"))
    required = ["setup.py", build["HELPER_NAME"], *(f"scripts/{name}" for name in re.findall(r'scripts / "([^"]+)"', text))]
    if "canonical = scripts if" in text:  # the plugin's own scripts/ supplies the helper and runtime resources
        required += ["scripts/standalone_build.py", *(f"scripts/{name}" for name in build["RUNTIME_RESOURCES"])]
    if 'parent / "libs" / "versioned-runtime"' in text:  # a checkout's canonical helper and runtime resources
        canonical = "../../libs/versioned-runtime"
        required.append(f"{canonical}/standalone_build.py")
        if "runtime_resources={}" not in text:
            required += [f"{canonical}/{name}" for name in build["RUNTIME_RESOURCES"]]
    for package in re.findall(r'application_resources"\]\(project, "(\w+)"\)', text):
        required += [
            f"{source}/{name}"
            for _, source, names in build["APPLICATION_SOURCE_FALLBACKS"].get(package, ()) for name in names
        ]
        embedded = [_glob_regex(pattern) for pattern in build["APPLICATION_RESOURCES"][package]]
        metadata = [_glob_regex(pattern) for pattern in build["APPLICATION_METADATA_RESOURCES"].get(package, ())]
        required += [
            path for path in candidates
            if any(p.match(path) for p in metadata)
            or (Path(path).suffix in _EMBEDDED_SUFFIXES and any(p.match(path) for p in embedded))
        ]
    return required


def _plugin_pyprojects() -> list[Path]:
    return sorted(REPO.glob("plugins/*/pyproject.toml")) + [REPO / "plugins/agent-index/server/pyproject.toml"]


@pytest.mark.parametrize("pyproject", _plugin_pyprojects(), ids=lambda p: p.parent.relative_to(REPO).as_posix())
def test_plugin_root_declares_source_and_data_cache_keys(pyproject: Path) -> None:
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    keys = [entry["file"] for entry in data["tool"]["uv"]["cache-keys"]]
    assert "pyproject.toml" in keys
    assert not any(key.startswith("src/**") or key.endswith("/*") for key in keys), keys
    patterns = [_glob_regex(key) for key in keys]
    data_files = [
        name for names in data["tool"].get("setuptools", {}).get("data-files", {}).values() for name in names
    ]
    plugin = pyproject.parent
    destinations = _packaged_destinations(plugin)
    required = (
        _tracked_sources(plugin) + data_files + _package_data(data)
        + [path for path in destinations if path.startswith("src/")]
        + _setup_inputs(plugin, _tracked(plugin) + destinations)
    )
    uncovered = [path for path in required if not any(p.match(path) for p in patterns)]
    assert not uncovered, f"{pyproject}: cache-keys miss {uncovered}"


# A dependency-free in-tree PEP 517 backend, so the uv test builds offline
# without resolving any build requirement. The project name is its directory.
_BACKEND = """\
import base64, hashlib, pathlib, zipfile

ROOT = pathlib.Path(__file__).resolve().parent
NAME = ROOT.name
DEPENDENCIES = ["cklib", "plainlib"] if NAME == "ckroot" else []


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    files = {path.relative_to(ROOT / "src").as_posix(): path.read_bytes() for path in ROOT.glob("src/*/*.py")}
    if (ROOT / f"{NAME}.py").is_file():
        files[f"{NAME}.py"] = (ROOT / f"{NAME}.py").read_bytes()
    if (ROOT / "scripts" / "helper.sh").is_file():
        files[f"{NAME}-0.1.0.data/data/share/{NAME}/helper.sh"] = (ROOT / "scripts" / "helper.sh").read_bytes()
    info = f"{NAME}-0.1.0.dist-info"
    requires = "".join(f"Requires-Dist: {name}\\n" for name in DEPENDENCIES)
    files[f"{info}/METADATA"] = f"Metadata-Version: 2.1\\nName: {NAME}\\nVersion: 0.1.0\\n{requires}".encode()
    files[f"{info}/WHEEL"] = b"Wheel-Version: 1.0\\nGenerator: mini\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n"
    record = "".join(
        f"{path},sha256={base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode()},{len(data)}\\n"
        for path, data in files.items()
    )
    files[f"{info}/RECORD"] = (record + f"{info}/RECORD,,\\n").encode()
    wheel = f"{NAME}-0.1.0-py3-none-any.whl"
    with zipfile.ZipFile(pathlib.Path(wheel_directory) / wheel, "w") as archive:
        for path, data in files.items():
            archive.writestr(path, data)
    return wheel
"""


def _write_project(directory: Path, project: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "_mini_backend.py").write_text(_BACKEND, encoding="utf-8")
    (directory / "pyproject.toml").write_text(
        '[build-system]\nrequires = []\nbuild-backend = "_mini_backend"\nbackend-path = ["."]\n\n' + project,
        encoding="utf-8",
    )


def _write_lib(root: Path, name: str, value: str, *, cache_keys: bool) -> None:
    package = root / name / "src" / name
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(f'VALUE = "{value}"\n', encoding="utf-8")
    (root / name / "scripts").mkdir()
    (root / name / "scripts" / "helper.sh").write_text(f"echo {value}\n", encoding="utf-8")
    project = f'[project]\nname = "{name}"\nversion = "0.1.0"\n'
    if cache_keys:
        project += (
            f'\n[tool.uv]\ncache-keys = [{{ file = "pyproject.toml" }}, {{ file = "src/{name}/**/*.py" }}, '
            '{ file = "scripts/**/*.sh" }, { file = "../shared/*.py" }]\n'
        )
    _write_project(root / name, project)


# Ambient uv/pip configuration must never redirect this offline test.
_AMBIENT = (
    "VIRTUAL_ENV", "UV_TARGET", "UV_PREFIX", "UV_CONFIG_FILE", "UV_INDEX_URL", "UV_EXTRA_INDEX_URL",
    "UV_DEFAULT_INDEX", "UV_FIND_LINKS", "UV_PYTHON_PREFERENCE", "PIP_TARGET", "PIP_PREFIX",
)


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is required")
def test_edit_without_version_bump_rebuilds_only_cache_keyed_lib(tmp_path: Path) -> None:
    uv = shutil.which("uv")
    assert uv is not None
    env = {key: value for key, value in os.environ.items() if key not in _AMBIENT}
    env.update({"UV_CACHE_DIR": str(tmp_path / "cache"), "UV_NO_CONFIG": "1", "NO_COLOR": "1"})
    _write_lib(tmp_path, "cklib", "v1", cache_keys=True)
    _write_lib(tmp_path, "plainlib", "v1", cache_keys=False)
    root = tmp_path / "ckroot"
    _write_project(
        root,
        '[project]\nname = "ckroot"\nversion = "0.1.0"\ndependencies = ["cklib", "plainlib"]\n\n'
        '[tool.uv]\ncache-keys = [{ file = "pyproject.toml" }, { file = "ckroot.py" }]\n\n'
        '[tool.uv.sources]\ncklib = { path = "../cklib" }\nplainlib = { path = "../plainlib" }\n',
    )
    (root / "ckroot.py").write_text('VALUE = "v1"\n', encoding="utf-8")

    def install(venv: str) -> tuple[str, str]:
        python = tmp_path / venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if not python.exists():
            subprocess.run(
                [uv, "venv", "--offline", "--no-config", "--python", sys.executable, str(tmp_path / venv)],
                env=env, check=True,
            )
        result = subprocess.run(
            [uv, "pip", "install", "--offline", "--no-config", "--python", str(python), str(root)],
            env=env, capture_output=True, text=True, check=True,
        )
        values = subprocess.run(
            [str(python), "-c", "import ckroot, cklib, plainlib; print(ckroot.VALUE, cklib.VALUE, plainlib.VALUE)"],
            capture_output=True, text=True, check=True,
        ).stdout.split()
        return result.stderr, " ".join(values)

    output, values = install("a")
    assert "Built cklib" in output and values == "v1 v1 v1"

    output, values = install("b")
    assert "Built cklib" not in output, output
    assert values == "v1 v1 v1"

    (root / "ckroot.py").write_text('VALUE = "v2"\n', encoding="utf-8")
    for name in ("cklib", "plainlib"):
        (tmp_path / name / "src" / name / "__init__.py").write_text('VALUE = "v2"\n', encoding="utf-8")

    output, values = install("c")
    assert "Built cklib" in output and "Built ckroot" in output, output
    assert values == "v2 v2 v1"  # the control lib without cache-keys serves its stale wheel

    _, values = install("a")
    assert values.split()[:2] == ["v2", "v2"]

    # An embedded non-src resource edit without a version bump also rebuilds the lib.
    (tmp_path / "cklib" / "scripts" / "helper.sh").write_text("echo v3\n", encoding="utf-8")
    output, _ = install("d")
    assert "Built cklib" in output, output
    assert (tmp_path / "d" / "share" / "cklib" / "helper.sh").read_text(encoding="utf-8").strip() == "echo v3"

    # So does a cross-directory input (like a checkout's ../../libs build helper),
    # both when it first appears and when it changes.
    shared = tmp_path / "shared" / "standalone_build.py"
    shared.parent.mkdir()
    shared.write_text("HELPER = 1\n", encoding="utf-8")
    output, _ = install("e")
    assert "Built cklib" in output, output
    shared.write_text("HELPER = 2\n", encoding="utf-8")
    output, _ = install("f")
    assert "Built cklib" in output, output
