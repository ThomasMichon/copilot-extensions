"""Parity guard for the still-live trusted UV materializer paths.

`worktree_manager._trusted_pointer_materializer` is a deliberate,
hand-maintained copy of the `uv`-editable canonical-reference materializer
logic that still lives in `tools/materialize_main.py` / `tools/uv_editable_ref.py`.
Because the trusted copy cannot import those repo `tools/` modules directly,
security and correctness fixes can silently diverge unless a test runs the same
scenarios through both implementations.

This file keeps only the parity surface that is still live after retiring the
old directory-pointer form repo-wide: `materialize_uv_editable_ref_into()` and
its supporting tree-comparison behavior. Legacy directory-pointer coverage stays
in `test_trusted_pointer_materializer.py`.
"""
from __future__ import annotations

import importlib.util
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from worktree_manager import _trusted_pointer_materializer as trusted

_TOOLS_MATERIALIZE_MAIN = Path(__file__).resolve().parents[2] / "tools" / "materialize_main.py"


def _load_canonical_materialize_main() -> Any:
    if not _TOOLS_MATERIALIZE_MAIN.is_file():
        pytest.skip("tools/materialize_main.py not reachable (not a full monorepo checkout)")
    spec = importlib.util.spec_from_file_location(
        "materialize_main_parity_reference", _TOOLS_MATERIALIZE_MAIN
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def canonical() -> Any:
    return _load_canonical_materialize_main()


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("editable", [False, True])
def test_declared_flat_reference_materialization_parity(
    tmp_path: Path, canonical: Any, nested: bool, editable: bool,
) -> None:
    for name, materializer in (("trusted", trusted), ("canonical", canonical)):
        root = tmp_path / name / "repo"
        flat = root / "libs" / "flat"
        flat.mkdir(parents=True)
        (flat / "pyproject.toml").write_text(
            '[project]\nname = "flat"\nversion = "1"\n'
            '[tool.setuptools]\npy-modules = ["flat_module"]\n',
        )
        (flat / "flat_module.py").write_text("value = 1\n")
        owner = root / "libs" / "owner" if nested else root / "consumer"
        owner.mkdir(parents=True)
        if nested:
            (owner / "src").mkdir()
        path = "../flat" if nested else "../libs/flat"
        (owner / "pyproject.toml").write_text(
            '[project]\nname = "owner"\nversion = "1"\n'
            '[tool.uv.sources]\nagent-flat = { path = "' + path
            + '", editable = ' + str(editable).lower() + " }\n",
        )
        consumer = root / "consumer"
        if nested:
            consumer.mkdir()
            (consumer / "pyproject.toml").write_text(
                '[tool.uv.sources]\nagent-owner = { path = "../libs/owner", editable = true }\n',
            )
        destination = tmp_path / name / "payload"
        shutil.copytree(consumer, destination)
        result = materializer.materialize_uv_editable_ref_into(
            source_consumer_dir=consumer, dest_consumer_dir=destination,
            canonical_root=root, dest_root=destination,
        )
        assert not any(row.startswith("SKIP") for row in result), result
        assert (destination / "libs" / "flat" / "flat_module.py").read_bytes() == (
            flat / "flat_module.py"
        ).read_bytes()
        assert not (destination / "libs" / "flat" / "src").exists()
        rewritten = destination / "libs" / "owner" if nested else destination
        assert "editable" not in (rewritten / "pyproject.toml").read_text()


def _symlink_to_or_skip(link: Path, target: Path, *, target_is_directory: bool = False) -> None:
    """Create ``link -> target``, skipping the test if this machine's account
    lacks symlink-creation privilege (``SeCreateSymbolicLinkPrivilege`` absent
    on Windows without admin/Developer Mode) -- same convention already used
    by ``test_pivot_registry.py``'s own symlink-tamper tests."""
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except OSError as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")


def _canonical_lib(root: Path, lib: str, *, version: str, content: str) -> Path:
    pkg = lib.replace("-", "_")
    d = root / "libs" / lib
    (d / "src" / pkg).mkdir(parents=True)
    (d / "src" / pkg / "__init__.py").write_text(content, encoding="utf-8")
    (d / "pyproject.toml").write_text(
        f'[project]\nname = "x"\nversion = "{version}"\n', encoding="utf-8"
    )
    return d


def _uv_editable_consumer(root: Path, *, lib: str, raw_path: str) -> Path:
    consumer_dir = root / "consumer"
    consumer_dir.mkdir(parents=True)
    (consumer_dir / "pyproject.toml").write_text(
        '[project]\nname = "consumer"\nversion = "0.0.0"\n'
        "\n[tool.uv.sources]\n"
        f'agent-{lib} = {{ path = "{raw_path}", editable = true }}\n',
        encoding="utf-8",
    )
    return consumer_dir


def _outcome(log: list[str]) -> str:
    assert len(log) == 1, log
    line = log[0]
    if line.startswith("OK"):
        return "ok"
    assert line.startswith("SKIP"), line
    if "is a symlink" in line:
        return "skip: is a symlink"
    # Split on ": " (colon-SPACE), not a bare ":" -- every SKIP message is
    # built as f"SKIP {path}: {reason}", and on Windows {path} starts with
    # a drive letter ("D:\...") whose colon has no following space.
    # Splitting on a bare ":" lands on THAT colon instead of the real
    # "path: reason" separator, leaving the rest of the (platform- and
    # scenario-specific -- trusted vs canonical builds under different tmp
    # subdirectories) absolute path IN the compared string and making two
    # otherwise-identical reasons compare unequal on Windows only.
    return f"skip: {line.split(': ', 1)[1].strip()}"


def _run_uv_editable_scenario(
    tmp_path: Path, canonical_mod: Any, *, name: str, build: Callable[[Path], None],
) -> tuple[str, str]:
    trusted_root = tmp_path / f"{name}-trusted" / "repo"
    build(trusted_root)
    trusted_dest = tmp_path / f"{name}-trusted" / "slot"
    shutil.copytree(trusted_root / "consumer", trusted_dest)
    trusted_log = trusted.materialize_uv_editable_ref_into(
        source_consumer_dir=trusted_root / "consumer",
        dest_consumer_dir=trusted_dest,
        canonical_root=trusted_root,
        dest_root=trusted_dest,
    )

    canonical_root = tmp_path / f"{name}-canonical" / "repo"
    build(canonical_root)
    canonical_dest = tmp_path / f"{name}-canonical" / "slot"
    shutil.copytree(canonical_root / "consumer", canonical_dest)
    canonical_log = canonical_mod.materialize_uv_editable_ref_into(
        source_consumer_dir=canonical_root / "consumer",
        dest_consumer_dir=canonical_dest,
        canonical_root=canonical_root,
        dest_root=canonical_dest,
    )

    return _outcome(trusted_log), _outcome(canonical_log)


@pytest.mark.parametrize("implementation", ["canonical", "trusted"])
@pytest.mark.parametrize("consumer_name,dependency,path,target_rel,allowed", [
    ("services/dispatch", "agent-dispatch", "../../plugins/agent-dispatch", "plugins/agent-dispatch", True),
    ("services/dispatch", "agent-dispatch", "../../apps/dispatch", "apps/dispatch", True),
    ("services/pull-requests", "agent-pull-requests", "../../apps/pull-requests", "apps/pull-requests", True),
    ("services/pull-requests", "agent-pull-requests", "../../plugins/agent-pull-requests", "plugins/agent-pull-requests", True),
    ("services/pr", "agent-pull-requests", "../../apps/pull-requests", "apps/pull-requests", True),
    ("services/pr", "agent-pull-requests", "../../plugins/agent-pull-requests", "plugins/agent-pull-requests", True),
    ("services/index", "agent-index", "../../apps/index", "apps/index", True),
    ("unrelated-service", "agent-dispatch", "../plugins/agent-dispatch", "plugins/agent-dispatch", False),
    ("unrelated-service", "agent-dispatch", "../apps/dispatch", "apps/dispatch", False),
    ("services/dispatch", "alias", "../../plugins/agent-dispatch", "plugins/agent-dispatch", False),
    ("services/dispatch", "alias", "../../apps/dispatch", "apps/dispatch", False),
    ("services/dispatch", "agent-dispatch", "../plugins/other-plugin", "plugins/other-plugin", False),
    ("services/dispatch", "agent-pull-requests", "../../apps/pull-requests", "apps/pull-requests", False),
    ("services/dispatch", "agent-dispatch", "../../apps/other", "apps/other", False),
])
def test_standalone_dispatch_package_reference_is_explicit(
    tmp_path: Path, canonical: Any, implementation: str, consumer_name: str,
    dependency: str, path: str, target_rel: str, allowed: bool,
) -> None:
    module = canonical if implementation == "canonical" else trusted
    root = tmp_path / "repo"
    if implementation == "canonical" and allowed and target_rel.startswith("plugins/"):
        repo_root = Path(__file__).resolve().parents[2]
        for lib_rel in ("libs/installer-engine", "libs/agent-procutil/src/agent_procutil"):
            shutil.copytree(
                repo_root / lib_rel,
                root / lib_rel,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "tests"),
            )
    target = root / target_rel
    pkg_dir = dependency.replace("-", "_")
    (target / "src" / pkg_dir).mkdir(parents=True)
    (target / "src" / pkg_dir / "__init__.py").write_text("VALUE = 1\n")
    (target / "pyproject.toml").write_text(
        f'[project]\nname = "{dependency}"\nversion = "0.1.0"\n'
        '[tool.uv.sources]\nagent-zdd = { path = "../../libs/zdd", editable = true }\n'
    )
    _canonical_lib(root, "zdd", version="0.1.0", content="VALUE = 2\n")
    consumer = root / consumer_name
    consumer.mkdir(parents=True)
    (consumer / "pyproject.toml").write_text(
        '[project]\nname = "standalone"\nversion = "0.1.0"\n'
        f'[tool.uv.sources]\n{dependency} = {{ path = "{path}", editable = true }}\n'
    )
    dest = tmp_path / "slot"
    shutil.copytree(consumer, dest)
    log = module.materialize_uv_editable_ref_into(
        source_consumer_dir=consumer, dest_consumer_dir=dest,
        canonical_root=root, dest_root=dest,
    )
    if not allowed:
        assert any(line.startswith("SKIP") for line in log)
        assert not (dest / "libs").exists()
        assert (dest / "pyproject.toml").read_bytes() == (consumer / "pyproject.toml").read_bytes()
        return
    lib_name = Path(path).name
    assert all(line.startswith("OK") for line in log), log
    assert (dest / f"libs/{lib_name}/src/{pkg_dir}/__init__.py").read_text() == "VALUE = 1\n"
    assert (dest / "libs/zdd/src/zdd/__init__.py").read_text() == "VALUE = 2\n"
    assert f'path = "libs/{lib_name}"' in (dest / "pyproject.toml").read_text()
    nested = dest / f"libs/{lib_name}"
    assert 'path = "../../libs/zdd" }' in (nested / "pyproject.toml").read_text()
    assert (nested / "../../libs/zdd").resolve() == (dest / "libs/zdd").resolve()


@pytest.mark.parametrize("implementation", ["canonical", "trusted"])
@pytest.mark.parametrize("layout", ["plugins", "apps"])
@pytest.mark.parametrize("linked", ["source", "tier"])
def test_standalone_dispatch_reference_refuses_symlinked_ancestors(
    tmp_path: Path, canonical: Any, implementation: str, layout: str, linked: str,
) -> None:
    module = canonical if implementation == "canonical" else trusted
    root = tmp_path / "repo"
    target_rel = "plugins/agent-dispatch" if layout == "plugins" else "apps/dispatch"
    target = root / target_rel
    (target / "src/agent_dispatch").mkdir(parents=True)
    (target / "src/agent_dispatch/__init__.py").write_text("VALUE = 1\n")
    (target / "pyproject.toml").write_text('[project]\nname = "agent-dispatch"\nversion = "0.1.0"\n')
    consumer = root / "services" / "dispatch"
    consumer.mkdir(parents=True)
    (consumer / "pyproject.toml").write_text(
        '[project]\nname = "standalone"\nversion = "0.1.0"\n'
        f'[tool.uv.sources]\nagent-dispatch = {{ path = "../../{target_rel}", editable = true }}\n'
    )
    dest = tmp_path / "slot"
    shutil.copytree(consumer, dest)
    source = consumer if linked == "source" else root / layout
    moved = tmp_path / "moved"
    source.rename(moved)
    _symlink_to_or_skip(source, moved, target_is_directory=True)
    log = module.materialize_uv_editable_ref_into(
        source_consumer_dir=consumer, dest_consumer_dir=dest, canonical_root=root, dest_root=dest,
    )
    assert any("is a symlink" in line for line in log), log
    assert not (dest / "libs").exists()


@pytest.mark.parametrize("implementation", ["canonical", "trusted"])
def test_reparse_point_detection_parity_across_materializers(
    tmp_path: Path, canonical: Any, implementation: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = canonical if implementation == "canonical" else trusted
    root = tmp_path / "repo"
    canon_lib = _canonical_lib(root, "zdd", version="0.1.0", content="VAL = 1\n")
    consumer = _uv_editable_consumer(root, lib="zdd", raw_path="../libs/zdd")
    dest = tmp_path / "slot"
    shutil.copytree(consumer, dest)

    # Simulate a Windows NTFS junction / reparse point (FILE_ATTRIBUTE_REPARSE_POINT = 0x400)
    # on canonical_lib even on filesystems/accounts without symlink creation privileges.
    real_lstat = Path.lstat

    class _FakeStat:
        def __init__(self, wrapped: Any, *, reparse: bool) -> None:
            self._wrapped = wrapped
            self.st_mode = wrapped.st_mode
            self.st_file_attributes = 0x400 if reparse else 0

    def fake_lstat(self: Path) -> Any:
        st = real_lstat(self)
        if self.absolute() == canon_lib.absolute():
            return _FakeStat(st, reparse=True)
        return st

    monkeypatch.setattr(Path, "lstat", fake_lstat)
    log = module.materialize_uv_editable_ref_into(
        source_consumer_dir=consumer, dest_consumer_dir=dest, canonical_root=root, dest_root=dest,
    )
    assert any("is a symlink" in line for line in log), log
    assert not (dest / "libs").exists()


def test_uv_editable_parity_expands_a_clean_reference_from_canonical(
    tmp_path: Path, canonical: Any,
) -> None:
    def build(root: Path) -> None:
        _canonical_lib(root, "zdd", version="0.1.0-dev5", content="real = True\n")
        _uv_editable_consumer(root, lib="zdd", raw_path="../libs/zdd")

    got_trusted, got_canonical = _run_uv_editable_scenario(
        tmp_path, canonical, name="uv-clean", build=build
    )
    assert got_trusted == got_canonical == "ok"


def test_uv_editable_parity_refuses_a_reference_missing_editable_true(
    tmp_path: Path, canonical: Any,
) -> None:
    def build(root: Path) -> None:
        _canonical_lib(root, "zdd", version="0.1.0-dev5", content="real = True\n")
        consumer_dir = root / "consumer"
        consumer_dir.mkdir(parents=True)
        (consumer_dir / "pyproject.toml").write_text(
            '[project]\nname = "consumer"\nversion = "0.0.0"\n'
            "\n[tool.uv.sources]\n"
            'agent-zdd = { path = "../libs/zdd" }\n',
            encoding="utf-8",
        )

    got_trusted, got_canonical = _run_uv_editable_scenario(
        tmp_path, canonical, name="uv-missing-editable", build=build
    )
    assert got_trusted == got_canonical
    assert "missing editable" in got_trusted


def test_uv_editable_parity_refuses_a_symlinked_canonical(
    tmp_path: Path, canonical: Any,
) -> None:
    def build(root: Path) -> None:
        canon = _canonical_lib(root, "zdd", version="0.1.0-dev1", content="real\n")
        outside = root.parent / "uv-outside-target"
        (outside / "zdd").mkdir(parents=True)
        (outside / "zdd" / "__init__.py").write_text("smuggled = True\n", encoding="utf-8")
        shutil.rmtree(canon)
        _symlink_to_or_skip(canon, outside / "zdd", target_is_directory=True)
        _uv_editable_consumer(root, lib="zdd", raw_path="../libs/zdd")

    got_trusted, got_canonical = _run_uv_editable_scenario(
        tmp_path, canonical, name="uv-symlinked-canonical", build=build
    )
    assert got_trusted == got_canonical == "skip: is a symlink"


def test_uv_editable_parity_fixes_up_a_nested_canonical_dependency(
    tmp_path: Path, canonical: Any,
) -> None:
    def _build(root: Path) -> Path:
        procutil = _canonical_lib(root, "agent-procutil", version="0.2.0-dev1", content="real = True\n")
        egg = procutil / "src" / "agent_procutil.egg-info"
        egg.mkdir(parents=True)
        (egg / "PKG-INFO").write_text("generated metadata\n", encoding="utf-8")
        venv = procutil / ".venv" / "lib"
        venv.mkdir(parents=True)
        (venv / "marker.txt").write_text("generated venv\n", encoding="utf-8")
        dep_dir = _canonical_lib(root, "zdd", version="0.1.0-dev1", content="real\n")
        (dep_dir / "pyproject.toml").write_text(
            '[project]\nname = "x"\nversion = "0.1.0-dev1"\n'
            'dependencies = ["agent-procutil"]\n'
            "\n[tool.uv.sources]\n"
            'agent-procutil = { path = "../agent-procutil", editable = true }\n',
            encoding="utf-8",
        )
        consumer_dir = root / "consumer"
        consumer_dir.mkdir(parents=True)
        (consumer_dir / "pyproject.toml").write_text(
            '[project]\nname = "consumer"\nversion = "0.0.0"\n'
            "\n[tool.uv.sources]\n"
            'agent-zdd = { path = "../libs/zdd", editable = true }\n',
            encoding="utf-8",
        )
        return consumer_dir

    trusted_root = tmp_path / "nested-trusted" / "repo"
    trusted_consumer = _build(trusted_root)
    trusted_log = trusted.materialize_uv_editable_ref_into(
        source_consumer_dir=trusted_consumer,
        dest_consumer_dir=trusted_consumer,
        canonical_root=trusted_root,
        dest_root=trusted_consumer,
    )

    canonical_root = tmp_path / "nested-canonical" / "repo"
    canonical_consumer = _build(canonical_root)
    canonical_log = canonical.materialize_uv_editable_ref_into(
        source_consumer_dir=canonical_consumer,
        dest_consumer_dir=canonical_consumer,
        canonical_root=canonical_root,
        dest_root=canonical_consumer,
    )

    for log in (trusted_log, canonical_log):
        assert all(not line.startswith("SKIP") for line in log), log

    for consumer in (trusted_consumer, canonical_consumer):
        nested_pp = (consumer / "libs/zdd/pyproject.toml").read_text()
        assert 'agent-procutil = { path = "../agent-procutil" }' in nested_pp
        assert "editable" not in nested_pp
        assert (consumer / "libs/agent-procutil/src/agent_procutil/__init__.py").read_text() == (
            "real = True\n"
        )
        assert not (consumer / "libs/agent-procutil/src/agent_procutil.egg-info").exists()
        assert not (consumer / "libs/agent-procutil/.venv").exists()


def test_lib_tree_matches_parity_ignores_only_relative_build_dir_names(
    tmp_path: Path, canonical: Any,
) -> None:
    build_root = tmp_path / "build" / "checkout"
    a = _canonical_lib(build_root, "zdd", version="0.1.0", content="x = 1\n")
    b = build_root / "libs" / "zdd-b"
    (b / "src" / "zdd").mkdir(parents=True)
    (b / "src" / "zdd" / "__init__.py").write_text("x = 2\n", encoding="utf-8")
    (b / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0.1.0"\n', encoding="utf-8")

    assert trusted._lib_tree_matches(a, b) is False
    assert canonical.uer.lib_tree_matches(a, b) is False

    c = build_root / "libs" / "zdd-c"
    (c / "src" / "zdd").mkdir(parents=True)
    (c / "src" / "zdd" / "__init__.py").write_text("x = 1\n", encoding="utf-8")
    (c / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0.1.0"\n', encoding="utf-8")
    (a / "build").mkdir()
    (a / "build" / "stray.txt").write_text("stray build artifact\n", encoding="utf-8")
    assert trusted._lib_tree_matches(a, c) is True
    assert canonical.uer.lib_tree_matches(a, c) is True


def test_uv_editable_parity_ignores_egg_info_in_comparison_and_materialization(
    tmp_path: Path, canonical: Any,
) -> None:
    def build(root: Path) -> None:
        canon = _canonical_lib(root, "zdd", version="0.1.0-dev5", content="real = True\n")
        egg = canon / "src" / "agent_zdd.egg-info"
        egg.mkdir(parents=True)
        (egg / "PKG-INFO").write_text("generated metadata\n", encoding="utf-8")
        venv = canon / ".venv" / "lib"
        venv.mkdir(parents=True)
        (venv / "marker.txt").write_text("generated venv\n", encoding="utf-8")
        _uv_editable_consumer(root, lib="zdd", raw_path="../libs/zdd")

    got_trusted, got_canonical = _run_uv_editable_scenario(
        tmp_path, canonical, name="uv-egg-info", build=build
    )
    assert got_trusted == got_canonical == "ok"

    for dest in (
        tmp_path / "uv-egg-info-trusted" / "slot",
        tmp_path / "uv-egg-info-canonical" / "slot",
    ):
        assert not (dest / "libs/zdd/src/agent_zdd.egg-info").exists()
        assert not (dest / "libs/zdd/.venv").exists()


@pytest.mark.parametrize("implementation", ["canonical", "trusted"])
def test_ancestor_reparse_point_junction_refused_in_parity(
    tmp_path: Path, canonical: Any, monkeypatch: pytest.MonkeyPatch, implementation: str,
) -> None:
    """Parity guard for Finding #1: a Windows reparse-point/junction ancestor at
    ``dest/apps`` must be refused identically by canonical ``materialize_main``
    and ``_trusted_pointer_materializer`` without writing through the junction."""
    module = canonical if implementation == "canonical" else trusted
    root = tmp_path / implementation / "repo"
    _canonical_lib(root, "zdd", version="0.1.0", content="VALUE = 1\n")
    source_consumer = root / "apps" / "dispatch"
    source_consumer.mkdir(parents=True)
    (source_consumer / "pyproject.toml").write_text(
        '[project]\nname = "agent-dispatch"\nversion = "0.1.0"\n'
        '[tool.uv.sources]\nagent-zdd = { path = "../../libs/zdd", editable = true }\n',
        encoding="utf-8",
    )

    dest = tmp_path / implementation / "dest"
    dest_apps = dest / "apps"
    dest_consumer = dest_apps / "dispatch"
    shutil.copytree(source_consumer, dest_consumer)

    real_lstat = Path.lstat

    class _JunctionStat:
        def __init__(self, wrapped: Any) -> None:
            self.st_mode = wrapped.st_mode
            self.st_file_attributes = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT

    def fake_lstat(self: Path) -> Any:
        st = real_lstat(self)
        if self.absolute() == dest_apps.absolute():
            return _JunctionStat(st)
        return st

    monkeypatch.setattr(Path, "lstat", fake_lstat)
    log = module.materialize_uv_editable_ref_into(
        source_consumer_dir=source_consumer,
        dest_consumer_dir=dest_consumer,
        canonical_root=root,
        dest_root=dest,
    )
    assert len(log) == 1 and log[0].startswith("SKIP") and "is a symlink" in log[0], log
    assert not (dest_consumer / "libs").exists()
