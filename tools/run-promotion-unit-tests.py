#!/usr/bin/env python3
"""Run the positively admitted unit packet once, with coverage and no child actors."""

from __future__ import annotations

import argparse
import _thread
import hashlib
import importlib
import importlib.machinery
import json
import os
import py_compile
import sys
import tempfile
import threading
import time
from pathlib import Path
from collections.abc import Callable
from typing import Any, TYPE_CHECKING
from unittest.mock import patch

if TYPE_CHECKING:
    from coverage import Coverage
    import pytest

from promotion_unit_contract import (
    PROFILE, UnitEvidenceError, admit_manifest, decode_json, manifest_digest, source_sha,
    verify_observations, verify_sources, windows_native_manifest,
)
from promotion_unit_analysis import Analysis, analyze_files
from promotion_unit_effects import UnitRun
# Inherited GIT_DIR, GIT_WORK_TREE or GIT_INDEX_FILE must not redirect checkout identity.
from validate_materialized_candidate import _git
import promotion_commit_units as derived_units
from promotion_unit_packet import verify_packet
from promotion_release_helpers import verify_helper_contract

ROOT = Path(__file__).resolve().parents[1]
PACKET = ROOT / "tools/promotion_unit_tests"


class FrameworkTemporaryPaths:
    @staticmethod
    def pytest_configure(config: pytest.Config) -> None:
        from pytest_portfolio_guard import pytest_configure

        pytest_configure(config)


def prepare_framework_io() -> None:
    if sys.platform == "win32":
        importlib.import_module("colorama")


def prepare_source_bytecode(root: Path, sources: dict[str, Any], temporary: Path) -> None:
    with patch.object(sys, "pycache_prefix", str(temporary)):
        for name in sources:
            if name.endswith(".py"):
                py_compile.compile(
                    str(root / name), doraise=True,
                    invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH,
                )


def derived_checkouts(args: argparse.Namespace) -> frozenset[str]:
    """Bind derived evidence to clean commits instead of per-file digests."""
    if args.windows_native:
        raise UnitEvidenceError("Windows-native qualification still requires a unit manifest")
    head, tree, tracked = derived_units.checkout_identity(ROOT, _git)
    if args.development_root is None:
        if head != args.source_sha:
            raise UnitEvidenceError("derived unit evidence must run at the exact source commit")
    else:
        if tree != args.candidate_tree:
            raise UnitEvidenceError("derived candidate evidence must run at the exact composed tree")
        if derived_units.checkout_identity(args.development_root.resolve(), _git)[0] != args.source_sha:
            raise UnitEvidenceError("derived candidate evidence requires the exact clean Dev commit")
    return tracked


def build_line_coverage(
    cov: Coverage, version: str, *, profile: str = PROFILE,
    only: frozenset[str] | None = None, analyses: dict[str, Analysis] | None = None,
) -> dict[str, Any]:
    data = cov.get_data()
    files = {}
    totals = dict(covered_lines=0, num_statements=0, missing_lines=0, excluded_lines=0)
    for filename in sorted(data.measured_files()):
        if only is not None and Path(filename).resolve().relative_to(ROOT).as_posix() not in only:
            continue
        lines = data.lines(filename)
        if lines is None:
            raise UnitEvidenceError("measured coverage file has no line data")
        analysis = analyses.get(filename) if analyses is not None else None
        _, statements, excluded, missing, _ = analysis or cov.analysis2(filename)
        summary = {
            "covered_lines": len(statements) - len(missing),
            "num_statements": len(statements), "missing_lines": len(missing),
            "excluded_lines": len(excluded),
        }
        for field, value in summary.items():
            totals[field] += value
        files[Path(filename).resolve().relative_to(ROOT).as_posix()] = {
            "executed_lines": sorted(lines), "summary": summary,
            "missing_lines": sorted(missing), "excluded_lines": sorted(excluded),
            "contexts": {str(line): sorted(contexts) for line, contexts in data.contexts_by_lineno(filename).items()},
            "functions": {}, "classes": {},
        }
    return {
        "meta": {
            "profile": profile, "collector": "coverage.py", "version": version,
            "scope": "file-line-contexts; function/class expansions intentionally omitted",
            "show_contexts": True, "branch_coverage": False,
        },
        "files": files, "totals": totals,
    }


def write_line_coverage(
    cov: Coverage, path: Path, version: str, *, profile: str = PROFILE,
    only: frozenset[str] | None = None, analyses: dict[str, Analysis] | None = None,
) -> None:
    report = build_line_coverage(cov, version, profile=profile, only=only, analyses=analyses)
    path.write_text(json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")


def isolate_framework() -> None:
    os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    os.environ.pop("PYTEST_ADDOPTS", None)
    os.environ.pop("PYTEST_PLUGINS", None)
    sys.dont_write_bytecode = True


def execute(prepare: Callable[[Path], tuple[Coverage, UnitRun]]) -> tuple[Coverage, UnitRun, int]:
    """Run the packet directory once in-process under the effect guards."""
    import pytest

    # Pytest's Windows capture adapter loads native console support before collection.
    prepare_framework_io()
    with tempfile.TemporaryDirectory(prefix="promotion-units-") as temporary:
        cov, run = prepare(Path(temporary))
        sys.addaudithook(run.audit)
        with (
            patch.object(tempfile, "tempdir", temporary),
            patch.object(sys, "pycache_prefix", temporary),
            patch.object(os, "open", run.guarded_open),
            patch.object(
                importlib.machinery.ExtensionFileLoader, "create_module",
                run.guarded_extension(importlib.machinery.ExtensionFileLoader.create_module),
            ),
            patch.object(threading.Thread, "start", lambda *_a, **_k: run.refuse("thread start")),
            patch.object(_thread, "start_new_thread", lambda *_a, **_k: run.refuse("thread start")),
            patch.object(time, "sleep", lambda *_a, **_k: run.refuse("sleep")),
        ):
            cov.start()
            run.ask_for_contexts(False)
            run.active = True
            try:
                result = pytest.main([
                    "-q", "-x", "--capture=sys", "-c", os.devnull, "-p", "no:cacheprovider",
                    "-o", "parametrize_long_str_id_strategy=legacy",
                    "--noconftest", "--import-mode=importlib", "--assert=plain",
                    "--log-file", str(Path(temporary) / "pytest.log"),
                    "--rootdir", str(ROOT), "--confcutdir", str(ROOT),
                    "--basetemp", str(Path(temporary) / "pytest"),
                    str(ROOT / derived_units.PACKET_DIRECTORY),
                ], plugins=[run, FrameworkTemporaryPaths()])
            finally:
                run.active = False
                cov.stop()
    return cov, run, int(result)


def run_derived(args: argparse.Namespace, started: float) -> int:
    """Run the whole reviewed directory and record the commit and the files read."""
    tracked = derived_checkouts(args)
    test_files = derived_units.selected_test_files(ROOT)
    untracked = sorted(set(test_files) - tracked)
    if untracked:
        raise UnitEvidenceError("unit test files are not committed: " + ", ".join(untracked))
    development = args.development_root.resolve() if args.development_root is not None else None
    args.output_dir.mkdir(parents=True, exist_ok=False)
    isolate_framework()
    import coverage
    import pytest

    include, omit = [str(ROOT / "**" / "*.py")], [str(ROOT / derived_units.PACKET_DIRECTORY / "**")]

    def prepare(temporary: Path) -> tuple[Coverage, UnitRun]:
        cov = coverage.Coverage(
            data_file=None, config_file=False, include=include, omit=omit,
            plugins=[lambda registry: registry.add_dynamic_context(run)],
        )
        run = UnitRun(cov, ROOT, None, temporary, test_files=test_files)
        return cov, run

    cov, run, result = execute(prepare)
    if result != pytest.ExitCode.OK:
        raise UnitEvidenceError(f"unit execution failed with pytest exit code {result}")
    imported = set(run.opened_sources)
    for module in tuple(sys.modules.values()):
        filename = getattr(module, "__file__", None)
        if filename and str(filename).endswith(".py"):
            path = Path(filename).resolve()
            if path.is_relative_to(ROOT):
                imported.add(path.relative_to(ROOT).as_posix())
    released = None
    if development is None:
        import promotion_release_scope

        scope = promotion_release_scope.load_scope(ROOT)
        released = scope.released if scope is not None else None
    sources = derived_units.verify_reads(ROOT, imported | run.opened_files, tracked=tracked, released=released)
    origins = None if development is None else derived_units.candidate_origins(development, ROOT, sources)
    cov.save()
    # Code compiled under a synthetic filename can resolve under ROOT without
    # being a file the run read, and a statement-free module (a docstring-only
    # __init__.py) can record line 0: targets are read files with statements.
    # Each analysis parses its file; keep the ones the filter computed for the writer.
    read = set(sources)
    data = cov.get_data()
    lines: dict[str, list[int]] = {}
    for name in data.measured_files():
        if Path(name).resolve().relative_to(ROOT).as_posix() in read:
            executed = data.lines(name)
            if executed is None:
                raise UnitEvidenceError("measured coverage file has no line data")
            lines[name] = sorted(executed)
    # The guards are off: parse in worker processes, never while the packet runs.
    workers = 1 if sys.platform == "win32" else min(8, os.cpu_count() or 1)
    analyses = {
        name: analysis for name, analysis in analyze_files(include, omit, lines, workers=workers).items()
        if analysis[1]
    }
    measured = sorted(Path(name).resolve().relative_to(ROOT).as_posix() for name in analyses)
    manifest = derived_units.build_manifest(
        nodes=run.collected, sources=sources, coverage_targets=measured,
        dev_sha=None if origins is None else args.source_sha,
        candidate_tree=None if origins is None else args.candidate_tree, origins=origins,
    )
    derived_units.verify_selection(manifest, ROOT)
    coverage_path = args.output_dir / "coverage.json"
    raw = build_line_coverage(
        cov, coverage.__version__, profile=manifest["profile"], only=frozenset(measured),
        analyses=analyses,
    )
    if development is not None and origins is not None:
        from promotion_development_map import build_mapping, validate_projection

        covered = {name: origins[name] for name in raw["files"]}
        mapping = build_mapping(
            dev_sha=args.source_sha, candidate_tree=args.candidate_tree,
            sources={origin: (development / origin).read_bytes() for origin in set(covered.values())},
            candidate_sources={name: (ROOT / name).read_bytes() for name in covered}, origins=covered,
        )
        validate_projection(raw, mapping)
        raw["development_mapping"] = mapping
    coverage_bytes = (json.dumps(raw, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    coverage_path.write_bytes(coverage_bytes)
    elapsed = time.monotonic() - started
    verify_observations(
        manifest["nodes"], run.collected, run.reports, run.effects, elapsed, manifest["max_seconds"],
    )
    if derived_checkouts(args) != tracked:
        raise UnitEvidenceError("the checkout changed during the derived unit run")
    proof = {
        "profile": manifest["profile"], "source_sha": args.source_sha,
        "manifest_sha256": manifest_digest(manifest), "elapsed_seconds": elapsed,
        "collected": run.collected, "reports": run.reports, "effects": run.effects,
        "imported_sources": sorted(imported), "coverage_file": coverage_path.name,
        "coverage_sha256": hashlib.sha256(coverage_bytes).hexdigest(),
    }
    (args.output_dir / "unit-proof.json").write_text(
        json.dumps(proof, indent=2, sort_keys=True) + "\n", encoding="utf-8",
    )
    (args.output_dir / "unit-manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8",
    )
    derived_units.verify_packet(
        args.output_dir, source_sha_value=args.source_sha, source_root=ROOT,
        development_root=development, candidate_tree=None if development is None else args.candidate_tree,
    )
    if time.monotonic() - started >= manifest["max_seconds"]:
        raise UnitEvidenceError("unit packet verification exceeded the whole-execution budget")
    print(f"Unit packet complete [{manifest['profile']}]: "
          f"{len(run.collected)} passed in {elapsed:.3f}s; {len(sources)} files read; coverage recorded once.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-sha", required=True, type=source_sha)
    parser.add_argument(
        "--manifest", type=Path,
        help="admitted inventory; default: the checkout's manifest, or derived evidence when it has none",
    )
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--development-root", type=Path)
    parser.add_argument("--candidate-tree", type=source_sha)
    parser.add_argument(
        "--windows-native", action="store_true",
        help="Windows-only, ten-minute local qualification; not promotion or PR-CI evidence",
    )
    args = parser.parse_args()
    started = time.monotonic()
    if (args.development_root is None) != (args.candidate_tree is None):
        raise UnitEvidenceError("candidate execution requires both Dev bytes and the composed tree")
    if args.manifest is None and derived_units.manifest_absent(ROOT):
        return run_derived(args, started)
    manifest = admit_manifest(decode_json(
        (args.manifest or ROOT / derived_units.LEGACY_MANIFEST).read_text(encoding="utf-8"),
    ))
    mapping = None
    if args.development_root is not None:
        from promotion_candidate_units import derive_manifest

        manifest, development, candidate = derive_manifest(
            manifest, development_root=args.development_root.resolve(), candidate_root=ROOT,
            dev_sha=args.source_sha, candidate_tree=args.candidate_tree,
        )
    verify_sources(ROOT, manifest["sources"])
    verify_helper_contract(ROOT, manifest, development_root=args.development_root)
    if args.windows_native:
        manifest = windows_native_manifest(manifest, platform=sys.platform)
    args.output_dir.mkdir(parents=True, exist_ok=False)
    isolate_framework()
    import coverage
    import pytest

    def prepare(temporary: Path) -> tuple[Coverage, UnitRun]:
        prepare_source_bytecode(ROOT, manifest["sources"], temporary)
        cov = coverage.Coverage(
            data_file=None, config_file=False,
            include=[str(ROOT / name) for name in manifest["coverage_targets"]],
            plugins=[lambda registry: registry.add_dynamic_context(run)],
        )
        run = UnitRun(cov, ROOT, manifest["sources"], temporary, nodes=manifest["nodes"])
        return cov, run

    cov, run, result = execute(prepare)
    elapsed = time.monotonic() - started
    if result != pytest.ExitCode.OK:
        raise UnitEvidenceError(f"unit execution failed with pytest exit code {result}")
    verify_observations(
        manifest["nodes"], run.collected, run.reports, run.effects,
        elapsed, manifest["max_seconds"],
    )
    imported = set(run.opened_sources)
    for module in tuple(sys.modules.values()):
        filename = getattr(module, "__file__", None)
        if filename and str(filename).endswith(".py"):
            path = Path(filename).resolve()
            if path.is_relative_to(ROOT):
                imported.add(path.relative_to(ROOT).as_posix())
    unexpected = imported - set(manifest["sources"])
    if unexpected:
        raise UnitEvidenceError("unadmitted local import closure: " + ", ".join(sorted(unexpected)))
    verify_sources(ROOT, manifest["sources"])
    cov.save()
    coverage_path = args.output_dir / "coverage.json"
    raw = build_line_coverage(cov, coverage.__version__, profile=manifest["profile"])
    if args.development_root is not None:
        from promotion_development_map import build_mapping, validate_projection

        raw["meta"]["profile"] = manifest["profile"]
        origins = {name: manifest["composition"]["origins"][name] for name in raw["files"]}
        mapping = build_mapping(
            dev_sha=args.source_sha, candidate_tree=args.candidate_tree,
            sources={name: development[name] for name in set(origins.values())},
            candidate_sources={name: candidate[name] for name in origins}, origins=origins,
        )
        validate_projection(raw, mapping)
        raw["development_mapping"] = mapping
    coverage_bytes = (json.dumps(raw, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    coverage_path.write_bytes(coverage_bytes)
    measured = {
        Path(name).resolve().relative_to(ROOT).as_posix() for name in cov.get_data().measured_files()
    }
    if mapping is None:
        complete = measured == set(manifest["coverage_targets"])
    else:
        origins = manifest["composition"]["origins"]
        complete = (
            measured <= set(manifest["coverage_targets"])
            and {origins[name] for name in measured}
            == set(manifest["composition"]["required_coverage_origins"])
        )
    if not complete:
        raise UnitEvidenceError(
            "coverage did not observe every admitted production target; missing: "
            + ", ".join(sorted(set(manifest["coverage_targets"]) - measured))
            + "; unexpected: " + ", ".join(sorted(measured - set(manifest["coverage_targets"])))
        )
    elapsed = time.monotonic() - started
    verify_observations(
        manifest["nodes"], run.collected, run.reports, run.effects,
        elapsed, manifest["max_seconds"],
    )
    proof = {
        "profile": manifest["profile"], "source_sha": args.source_sha,
        "manifest_sha256": manifest_digest(manifest), "elapsed_seconds": elapsed,
        "collected": run.collected, "reports": run.reports, "effects": run.effects,
        "imported_sources": sorted(imported), "coverage_file": coverage_path.name,
        "coverage_sha256": hashlib.sha256(coverage_bytes).hexdigest(),
    }
    (args.output_dir / "unit-proof.json").write_text(
        json.dumps(proof, indent=2, sort_keys=True) + "\n", encoding="utf-8",
    )
    (args.output_dir / "unit-manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8",
    )
    verify_packet(
        args.output_dir, expected_source_sha=args.source_sha,
        expected_manifest=manifest, source_root=ROOT, development_root=args.development_root,
        allow_windows_native=args.windows_native,
    )
    if time.monotonic() - started >= manifest["max_seconds"]:
        raise UnitEvidenceError("unit packet verification exceeded the whole-execution budget")
    print(f"Unit packet complete [{manifest['profile']}]: "
          f"{len(run.collected)} passed in {elapsed:.3f}s; coverage recorded once.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (UnitEvidenceError, OSError, json.JSONDecodeError) as error:
        print(f"promotion unit evidence: {error}", file=sys.stderr)
        raise SystemExit(1)
